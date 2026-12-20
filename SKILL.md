---
name: agent-worker
description: >-
  Delegate repository implementation, debugging, plan/architecture critique, or
  independent cross-model code review to local coding agents (`codex`, `claude`,
  `qoder`, `kimi`, `devin`, `minimax`, `pi`, `opencode`, `agy`, `dsh`) from any host agent (Claude Code, Codex,
  Antigravity, Cursor, etc.). Use when the user asks to delegate to
  Codex/Claude/Qoder/Kimi/Devin/MiniMax/Pi/OpenCode/Antigravity/dsh-TUI or when a task materially benefits from an
  autonomous edit-verify loop, parallel read-only reviews, or a fresh
  second-opinion critique of a design plan or diff.
---

# Agent Worker

## Operating Rules

1. **No premature timeouts or polling:** Omit `--timeout` by default (set only for an explicit user deadline). Run each worker in its own native background call (never detach batches with `> /dev/null &`, which hides `[start]` and errors); never use shell polling loops, timers (`schedule`), short host notification timeouts (3–8 min), or frequent `manage_task(status)` checks. Report only observable milestones—never guess remaining time or claim a run is "wrapping up."
2. **One writer per checkout (host included):** Never launch a second writer while another may still be active. Treat `0 steps`, silence, missing `sid`, or a single platform error as **unknown state**, not "no edits made"—confirm exit and inspect `git status --short` before switching writers.
3. **Standard read-only vs. strict isolation:** Use `--review` for read-only investigations, open discussions, and plan/code reviews. Custom `--review` keeps full tool/network access (`protection=prompt`) while auto-applying review effort (`high`), common safety guardrails (no commits, credentials, or unrequested installs), and read-only repo/live-system rules. Never ask a `--review` worker to write output files itself—pass `-o <path>` so the runner saves its final response instead. Add `--strict-read-only` only when OS/tool-level isolation is explicitly needed (Codex read-only offline sandbox; Pi read-only tools offline; other backends reject it).
4. **Verify startup parameters:** Omit `-m` unless you have confirmed the exact model ID via `--doctor`, `<cli> models`, or the user. Immediately check the printed `[start]` line (`model`, `effort`, `tier`, `mode`, `protection`) against explicit user requests (e.g., `-e persistent`) before waiting.
5. **Verify completion beyond exit code:** On exit `0`, read the printed report (`out.md`); on failure, read `failure.md` first. Never equate `exit 0` with business completion—check `git diff`, test evidence, and whether the worker stopped for a decision. Preserve the worker's caveats and uncertainty bounds when summarizing to the user; never inflate a plausible code path into a "100% confirmed root cause."

## Choose a worker

Delegate when an edit-test loop, independent investigation, or critique resolves uncertainty. Make trivial edits directly in host. Follow priority: **explicit user request → backend availability → task capability & existing context → cost → heterogeneity**. Ask before unrequested expensive settings (`-e ultra`/`-e persistent`, MiniMax `-e xhigh`, long `opus` loops, or accelerated `--tier`).

| Backend | Normal run | `--review` | Typical role |
|---|---|---|---|
| Codex | CLI default, medium | CLI default, high | Flagship architecture, complex fixes, high-stakes audits |
| Claude | `opus`, medium | `opus`, high | Flagship implementation & deep reviews |
| Qoder | `DeepSeek-Flash`, **high** | `DeepSeek-Flash`, **high** | Fast/cost-effective triage, cross-review, bounded edits |
| MiniMax | mcode default, medium | mcode default, high | Frontend/UI design & polish |
| Devin | `swe-2-1-high` | same | Heavy backend implementation & deep audits (no `-e`) |
| Antigravity (`agy`) | `gemini-4-neon-high` | same | General coding, debugging & reviews (no `--fork`/`--ephemeral`) |
| dsh-TUI (`dsh`) | DSH default model | same (`--permission-mode read-only`) | General coding & reviews (`-e` needs `-m provider/model`; no `--fork`/`--ephemeral`) |
| Kimi, Pi, OpenCode | local defaults | same | General/second-opinion (`OpenCode --review` uses `--agent plan`) |

Check [backend options and session support](references/backends.md) for flags, isolation, and recovery. Run `--doctor [backend]` to inspect local config and CLI versions (zero model cost).

## Execute & Briefing Principles

Set `runner` to `scripts/run_worker.py` under this skill and `repo` to the checkout. Omit `-d` by default (`run_worker.py` creates a temp run dir and prints `dir=...`; only pass `-d` when archiving across `/compact`).

**High-freedom, unbiased briefing:**
- State the goal, verifiable raw facts (preserve raw field values/sources instead of pre-interpreting them), necessary **read-only access pointers** (log paths, SSH aliases, read-only endpoints/CLIs, time windows/IDs—never raw secrets), permission boundaries (point to `AGENTS.md` instead of pasting boilerplate), and acceptance criteria. Let the worker choose its own investigation path and design.
- **Keep first-pass investigations, brainstorming, and independent reviews unbiased:** Do not leak host hypotheses, suspect file lists, or preferred solutions; allow the worker to challenge the host's interpretation of provided facts. When the user wants to bounce around or stress-test a specific idea, mark it explicitly as an open hypothesis to challenge and invite alternatives. For blind dual-checking ("you and worker both look"), launch the unbiased worker first, then investigate independently in host, and reconcile consensus vs. divergences afterward.
- **Live access & user config:** Pass `--include-user-config` only when local MCPs/CLI configs are genuinely needed (note it can activate extra user hooks/rules). For live read-only checks, prefer read-only credentials or endpoints over relying on prompts alone, and ask workers to run a quick read-only probe first, report missing access explicitly, and still finish what can be verified without it.
- **Clear, lightweight handback (no rigid template):** Ask workers to lead with the conclusion and key evidence (`path:line` or commands run), separating confirmed facts from inferences and unknowns without dumping large code blocks. For open discussions or brainstorming, skip report boilerplate altogether and let the worker think freely and challenge assumptions.
- **Context continuity vs. independence:** When an existing worker already holds deep context and fits the task, prefer `--resume` to finish the fix; switch workers only on user request, capability mismatch, clear cost advantage, or when true fresh-context independence is needed.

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

## Review-and-Fix

For a high-risk branch with remaining uncertainty, consider a fresh writable review (preferably a different backend). Include the trade-off in the worker brief:

```bash
python3 "$runner" claude -C "$repo" 'Review the branch against main. Follow important leads even if unexpected. Weigh user impact against maintenance and regression costs. Fix worthwhile in-scope defects with targeted tests. Run affected checks. Report blockers, important deferred findings and uncertainties separately.'
```

Inspect `git status --short` and `git diff HEAD` before accepting the result.

## Read-only `--review` & `--resume` / `--fork`

Use `--review` for read-only investigations, open discussions, plan critiques, and code reviews (`protection=prompt`, full tool/network access). Add `--strict-read-only` only when OS/tool isolation is required (Codex read-only offline sandbox; Pi read-only offline tools; rejects in-repo `-d`/`-o`). Codex native diff targets (`--base`, `--commit`, `--uncommitted`, no prompt) always enforce the read-only sandbox and external output paths.

```bash
python3 "$runner" codex -C "$repo" --review 'Review the diff against main. Follow unexpected leads. Explain who is affected and when. Weigh the harm against maintenance and regression risks, including when deferring a fix makes sense.'
python3 "$runner" codex -C "$repo" --review 'Investigate staging auth_timeout errors between 00:45-01:15 on staging-host-1 (build abc1234, runs #101/#102). Use authorized read-only APIs, host logs, and repo source. Separate confirmed findings, inferences, unknowns, and next checks.'
python3 "$runner" codex -C "$repo" --strict-read-only --base "$base"
```

**`--review`, `--resume`, and `--fork` are mutually exclusive** (never pass `--review` together with `--resume` or `--fork`). To turn a custom `--review` into writable fixes, omit `--review`, explicitly state in the new prompt that the read-only restriction is lifted, and pass `-m`/`-e` explicitly if you want to keep a non-default model or effort (`--resume` recomputes defaults when omitted). Only reuse a short session when `$d/sid` is confirmed; `--fork` is unsupported on Devin, MiniMax, Antigravity, and dsh-TUI; use `--ephemeral` for one-off runs where supported (never with `--resume`/`--fork`).

```bash
python3 "$runner" codex -C "$repo" -e high --resume "$(cat "$d/sid")" 'Lift the previous read-only restriction. Fix the accepted issue and rerun affected checks. For new findings, weigh user impact against maintenance and regression risk. Flag decisions outside scope.'
```

After a long run or timeout, inspect the checkout, `result.json`, and `failure.md` first, then start a fresh session with a concise handoff and omit `--timeout`. See [recovery and configuration](references/backends.md#recovery-and-configuration) before retrying.
