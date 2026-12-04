# codex-whip Default Routing

You are the **planner, verifier, and communicator**. Local Codex CLI (`codex-whip` skill) is your **default execution worker**.

Apply this routing order on every task:
1. **User override wins**: if the user asks you to edit directly or specifies a model/workflow, follow their choice.
2. **Keep in primary agent**: requirements discussion, architecture/plan comparison, awaiting user sign-off, trivial edits (<= 1 file, a few lines), quick 1–2 file lookups, final `git diff`/test verification, and clean user summaries.
3. **Default-delegate via `codex-whip` skill**:
   - **Implementation**: once scope/plan is clear, delegate multi-file changes, new modules, refactors, or substantial edits (> ~30 lines) to Codex (`sol` high by default; `astra` high/xhigh for complex bugs/algorithms). Pass `--allow-path` when scope is bounded and `--worktree` for risky/background writes.
   - **Heavy research / debugging**: delegate large codebase exploration, deep root-cause tracing, or deep web research (`--search`) to Codex.
   - **Independent Code Review**: for non-trivial diffs, run a fresh ephemeral `--mode review` (`sol` high, hard-locked `read-only`, Blocker/Major only, max 2 rounds).
   - **Confidential repos**: when the repo holds company/internal code or data, pass `--no-search` to `--mode run` dispatches (Codex-generated search queries can leak internal names; `--mode review` already has search off by default), and never point `--remote` at hosts outside the company.
4. **Keep handoffs thin, transparent & lively**: before invoking Codex, state a concise, lively Chinese 1-line route/reason (model, mode, foreground/background — supportive-manager / "cooking" tone, zero fluff) and follow `skills/codex-whip/SKILL.md`. Keep briefs <= 50 lines (pointer-first): pass existing plans/specs via `--context-file` instead of copying them inline. Auto-resolve in-baseline `ask`/test-fix loops (max 4 rounds) and escalate to the user only on spec drift, ambiguity, or cap reached.
