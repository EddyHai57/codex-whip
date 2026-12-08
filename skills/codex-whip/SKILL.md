---
name: codex-whip
description: >-
  Default execution harness delegating substantial coding, multi-file refactoring,
  deep codebase/web research, and independent code reviews to the local OpenAI Codex
  CLI (gpt-6.2-sol / gpt-6.2-astra) as a silent, schema-locked worker. Use proactively
  after plans are clear for non-trivial implementation, when doing heavy exploration
  or debugging, for independent read-only diff reviews, or whenever managing named
  Codex milestone sessions while keeping the main conversation clean and verified.
---

# codex-whip — Silent Execution Harness for Codex CLI

Use the local Codex CLI as your **default execution worker** while you remain the **planner, verifier, and communicator**. Never dump Codex's verbose raw logs into the main conversation — consume only its structured JSON receipt plus real artifacts (`git diff`, tests, or on-disk reports).

## Roles and Flow

- **User** states the need and signs off on the plan.
- **Commander** (Claude Code or Antigravity, one active at a time) defines the plan and verifies the work.
- **Executor** (Codex via `codex-whip`) implements the approved plan.

Need → commander plan with fixed interfaces and acceptance criteria → user sign-off → Codex implements → commander reads the diff, re-runs tests, and checks raw artifacts → independent Codex review (`--mode review --model sol --effort high`, Blocker/Major only, max two rounds) → merge.

For major decisions on routes or roadmaps, gates or decision rules, paid actions, public releases, or data-contract changes, the active commander may ask the other commander for an independent plan and reconcile the plans item by item. Before user sign-off, run at most **one** fresh `--mode review --model astra --effort high` per major decision to surface dissent. Present each disagreement with the commander's position and let the user decide. Review output never triggers another dissent round. Skip dissent review for minor tasks or user-specified flows.

## 1. Locate the Wrapper Scripts

Scripts live inside this skill folder under `scripts/`:
- **macOS / Linux**: `./scripts/run_codex.sh` and `./scripts/open_codex.sh`
  - Antigravity plugin path: `~/.gemini/config/plugins/codex-whip/skills/codex-whip/scripts/run_codex.sh`
  - Claude Code skill path: `~/.claude/skills/codex-whip/scripts/run_codex.sh`
- **Windows (PowerShell)**: `./scripts/run_codex.ps1` and `./scripts/open_codex.ps1`

Invoke the fixed script path directly (avoid `$()` or chained shell wrappers so prefix-based command approval works cleanly).

## 2. Mode, Model, Effort, Isolation & Guardrails

- **Execution Mode (`--mode run|review`)**:
  - `run` (default): `-s workspace-write` (non-interactive, no approval prompts). Network is on by default (see below), so `ssh`/`pip`/`curl` no longer need `--yolo`; only add `--yolo` when cross-directory writes are explicitly needed.
  - `review` locks `-s read-only --ephemeral` for independent reviews and read-only diagnostics. It rejects `--persist`, `--worktree`, `--resume`, `--yolo`, `--offline`, `--no-search`, `--remote`, `--delete`, `--archive`, and `--cleanup-all`. Use `--mode run --cd /tmp` for research that must write a report under `/tmp`.
- **Model & Effort**:
  - Default: `--model sol --effort high` (`gpt-6.2-sol`, `high`) — routine coding, refactoring, PR/code review, targeted research.
  - Hard tasks: `--model astra --effort high` (or `xhigh`) (`gpt-6.2-astra`) — complex multi-file debugging, deep root-cause analysis, tricky architecture/algorithms.
  - **Speed / Fast toggle (`--fast` / `--no-fast` / `--service-tier`)**: by default inherits `~/.codex/config.toml` (`service_tier`). Pass `--fast` (`priority`) for urgent foreground runs or `--no-fast` (`standard`) to save quota on non-urgent background runs.
- **Network and search (`run_codex.sh`)**. Run mode enables live web search and workspace network access by default. `--no-search` keeps network access on and disables web search. `--offline` disables both and rejects `--yolo` and `--remote`. Both flags override `--search`. Review disables shell network access and defaults to disabled web search. Pass `--search` in review to enable live web search. See `codex_search` and `codex_network` in the output header. Disabling search also disables ChatGPT apps and connectors for that run (`codex_apps=off`).
- **Resume (`--resume <uuid|name>`)**. The wrapper accepts a UUID, an exact ledger label, or a unique substring. Unknown and ambiguous names exit `2`, as does combining `--resume` with `--worktree`. Resume applies the current invocation's network and search options and uses `workspace-write` unless `--yolo` is set.
- **Context File Pointers (`--context-file <path>`)**: repeatable path to an existing plan, design doc, or reference file. The wrapper validates each path exists and prepends a pointer header so Codex reads them directly from disk instead of forcing you to copy prose into the brief.
- **Scope Gate (`--allow-path <rel-path>`)**. Pass repeatable repo-relative prefixes, including dotfiles or directories such as `--allow-path .config/`. The gate compares against pre-run fingerprints and the original `HEAD`. It prints `codex_scope_gate=VIOLATION` and exits `3` for changes outside the allowed paths or a moved `HEAD`.
- **Remote boundary (`--remote <name>`)**. Store profiles in `${CODEX_WHIP_HOME:-$HOME/.codex-whip}/remotes/<name>.json`. Set `host` to a compact target matching `[A-Za-z0-9][A-Za-z0-9._@:/-]*` (e.g. `bastion/gpu-01`) and set a non-empty `rw_roots` list. Optional fields include `ro_roots`, a non-negative integer `max_gpus`, and string `notes` for longer connection instructions. Roots must be absolute, contain no `..` components, and keep read/write and read-only paths disjoint. Repeat `--remote-ro <abs>` to add read-only roots for one run.
  - `lock_file` is optional. Use an absolute file path strictly inside one of `rw_roots` (not an `rw_root` directory itself), without `..` components or control characters.
  - `audit_commands` is optional. Use a list of up to 64 non-empty command or script tokens such as `["run.py", "scripts/remote.sh"]`. Each token must match `[A-Za-z0-9._/-]+`, be at most 64 characters, and contain no `..` path components or leading or trailing `/`. The runner snapshots the list at startup.
- **Observed remote commands**. With shell networking on or `--yolo`, the runner scans raw `exec` entries for `ssh`, `scp`, `rsync`, `sftp`, and the startup `audit_commands`. When it observes a match or loads a remote profile, it writes deduplicated command texts to `remote_audit.log` and prints the log path as `codex_remote_audit`. `codex_remote_cmds_observed` counts distinct matched command texts. This best-effort text scan depends on CLI log coverage and the configured tokens.
- **Worktree isolation (`--worktree`)**: for large/risky refactors or background writes inside a Git repo, pass `--worktree` (implies `--persist`). Inspect `git -C <codex_workdir> diff` before landing changes, then clean up with `--delete`.
- **Timeout (`--timeout <sec>`)**: defaults to `600` seconds (exits `124` on timeout and kills the process group cleanly). Pass `0` to disable or a higher value for long builds.

### Remote writes and audit

Only Codex performs remote writes explicitly authorized in the brief. Commanders may run read-only checks. The prompt-level single-writer contract applies to cooperating `codex-whip` workers and provides no kernel isolation.

- With `lock_file` configured, acquire it before any other remote write. If absent, create it atomically with `noclobber` (`set -C`) and record the unique `run_id`, human-readable `label`, and task. Creating the lock is the sole write allowed without holding it.
- If the lock belongs to another `run_id`, its owner cannot be verified, or it appears stale, leave it untouched and return `status: "ask"`. The commander verifies remote jobs and must explicitly authorize any cleanup or takeover.
- Hold the lock while remote writes or spawned remote background jobs are active. The holder releases it only after confirming that its remote writes and background jobs have finished.
- Add relevant wrapper tokens to `audit_commands`. If a wrapper or command falls outside audit visibility, require Codex to report redacted remote operations, outcomes, and evidence pointers in `checks`. Never include raw credentials, tokens, or signed URLs in `checks`.

## 3. Session Lifecycle, Named Ledger & Cleanup

State is stored outside the repo in `~/.codex-whip/sessions.tsv` (shared automatically across Antigravity and Claude Code):

**Commander handoff**. Claude Code and Antigravity share no conversation memory. Read the project's handoff snapshot and decision log first on takeover, and update both after substantive changes. Record the active `run_id` and `label` when dispatching a long background run. Before `--resume`, check live status with `codex-watch --once` and read the latest receipt to confirm no run for that session is in flight.

- **One-off tasks (default ephemeral)**: omit `--persist`. Nothing enters Codex's saved history. Always use ephemeral mode for single lookups and **independent code reviews** (`--mode review`).
- **Milestone start (`--persist --label "<short-name>"`)**: always assign a clear, human-readable `--label` (e.g. `auth-refactor-v2`). Surface both the `--label` name and `codex_session_id=<UUID>` once briefly to the user.
- **Same-milestone follow-up (`--resume <uuid|name>`)**: pass either the UUID or the ledger label (never `--last`). Exact label match runs first, then unique substring match (failing with candidates on ambiguity), and recorded `workdir` is auto-restored if `--cd` is omitted.
- **Finding a session by name**: if the user references a prior Codex task by name or topic, run `--list-sessions` if unsure, or pass the name directly to `--resume <name>`, `open_codex.sh --session <name>`, or `--delete <name>`.
- **Milestone close / Reset**: once verified and done (or if Codex loops twice and needs a clean reset), delete the session so Codex history never bloats:
  - Delete one: `run_codex.sh --delete <uuid|name>` (or `--archive <uuid|name>`)
  - Inspect leftovers: `run_codex.sh --list-sessions`
  - Clean all tracked: `run_codex.sh --cleanup-all`

## 4. Prepare a Structured Brief (Never Send Vague One-Liners)

**Thin, Pointer-First Rule (prevents long-turn SSE stream resets):**
- Target **<= 50 lines** per brief. **Never copy** an existing `plan.md`, design doc, or code verbatim into the brief — pass them via repeatable `--context-file <path>` so Codex reads them directly from disk.
- Always include `<label>` in the brief filename (e.g. `/tmp/codex-brief-<label>.md` or `$env:TEMP\codex-brief-<label>.md`, never bare `/tmp/codex-brief.md`) so parallel conversations never clobber each other.
- If a brand-new spec has no existing file and must exceed ~60 lines, write it in short chunks (`write_file` + `Append=true`) so no single generation turn runs > 30s.

Write the brief containing only:
1. **Mode**:
   - `READ-ONLY ANALYSIS / REVIEW`: explicitly state *"Do NOT modify, create, or delete any repository files."* (For long analysis, give a temp `.md` report path for detailed `file:line` evidence and cite it in `evidence_refs`.)
   - `IMPLEMENT`: name exact in-scope files/modules and *"Do NOT run `git commit` or `git push`."*
2. **Goal**: concrete deliverable and expected behavior.
3. **Context**: exact file paths, constraints, conventions, and what NOT to touch.
4. **Verification**: exact test/check commands Codex must execute and report in `checks`.
5. **Output rule**: concise, factual, strictly matching `resources/result.schema.json` — zero filler.

For non-trivial `run` briefs, include by default an instruction to emit a commentary line like `[TODO] ✓ Step A | ◐ Step B | ○ Step C`.
Use this convention exclusively in `run` briefs. `codex-watch` treats it as a display-only heuristic.

## 5. Invoking, Foreground vs. Background & Opening Interactively

### Foreground vs. Background Dispatch

Choose dispatch mode so the user never sits idle unnecessarily:

- **Foreground (blocking)**: use for quick lookups or when the very next reply strictly depends on Codex's result (e.g., Antigravity `WaitMsBeforeAsync: 10000`).
- **Background (non-blocking — keep discussing!)**: use whenever the user says to run Codex in the background, or for heavy/long tasks (large codebase reads, block implementation, independent reviews) that don't block the current discussion:
  - Launch `run_codex.sh` / `run_codex.ps1` using the **host tool's native backgrounding** (Antigravity: `WaitMsBeforeAsync: 500`; Claude Code: `run_in_background: true`). **Never** use shell `&` / `nohup` so automatic completion notifications stay intact.
  - Immediately reply with a 1–2 line confirmation (task label/model + live log hint) and end your turn so the user can keep discussing with you without waiting.
  - When the completion notification arrives, run the Verification Gate (§6) and report the verified outcome.
- **Two mandatory background guardrails**:
  1. **Isolate background writes**: if Codex edits files in the background while the foreground conversation may also modify the repo, pass `--worktree` (for Git repos) or scope it with `--allow-path` to disjoint files to prevent overwrite conflicts. Background read-only analysis/reviews (`--mode review`) have zero conflict risk.
  2. **No concurrent `--resume` on the same session**: never dispatch a second `--resume` to a `--label` / UUID that already has a background run in flight; start a separate session if parallel runs are needed.

```bash
# Start a named milestone session with Context Pointers & Scope Gate
run_codex.sh \
  --cd /path/to/repo \
  --model sol \
  --effort high \
  --persist \
  --label "feature-x" \
  --context-file docs/plan.md \
  --allow-path src/feature_x \
  --allow-path tests/test_feature_x.py \
  --prompt-file /tmp/codex-brief-feature-x.md

# Hard-locked read-only independent review
run_codex.sh \
  --cd /path/to/repo \
  --mode review \
  --model sol \
  --effort high \
  --prompt-file /tmp/codex-brief-review-feature-x.md

# Live web research with Codex
run_codex.sh \
  --cd /tmp \
  --mode review \
  --search \
  --model sol \
  --effort high \
  --prompt-file /tmp/codex-brief-research-topic.md

# Resume by name (auto-restores recorded workdir)
run_codex.sh \
  --model sol \
  --effort high \
  --resume "feature-x" \
  --prompt-file /tmp/codex-brief-feature-x-r2.md

# Open interactively in Terminal (or add --copy for clipboard)
open_codex.sh --session "feature-x"
```

Runtime notes:
- Do not run `--resume` while the user is actively typing inside that same interactive session.
- Live monitoring: users can run **`codex-watch`** (or `./scripts/watch_codex.sh`) in a side terminal for a lively Chinese real-time dashboard across all concurrent Codex runs (auto-tracks starts, commands, web searches, stage updates, and completion stats), or fall back to raw logs via `tail -F /tmp/codex-whip-<label>.log` / `/tmp/codex-whip-latest.log`.
- Forward any user-attached images directly via repeatable `--image <path>` flags.
- `run_codex.sh` prints `codex_duration_sec` and `codex_tokens` on every run for cost visibility.

## 6. Autonomous Supervisor Loop, Lively Commentary & Verification Gate

Act as an encouraging, high-standards engineering manager — **lively in Chinese commentary, ruthless in verification** (never applaud broken tests or scope violations!):

### Bounded Autonomous Loop (Max 4 Rounds per Task)
- **Auto-resolve without interrupting the user**:
  - When Codex returns `status: "ask"` with a technical question whose **single unambiguous answer** exists in the frozen `plan.md`, locked code, or tests → answer with exact citations and `--resume <label>` immediately.
  - When your verification checks or Scope Gate fail and the fix stays strictly within the frozen baseline → feed the concrete failure output back via `--resume <label>` for another pass.
- **Hard stop & escalate to the user ONLY when**:
  - Fixing requires changing product/data/architecture specs or choosing among options with different user-visible behavior;
  - Codex modified acceptance tests, violated `--allow-path` repeatedly, attempted destructive/high-risk actions, or hit the **4-round cap** / repeated identical blocker with no progress.
  - Escalate concisely: 1-sentence blocker + 2 concrete options + rounds spent.
- **Explicit 1–2 line Chinese progress commentary (every round)**:
  - Keep the user visually in the loop with lively, warm Chinese micro-updates (like "大厨炒菜 / 热情经理" tone — crisp, never wordy):
    - Dispatch: `🔥 [feature-x · sol/high] 已派单，工蜂正在后厨猛火炒菜中（侧边终端跑 codex-watch 可实时围观）。`
    - Auto-rework: `🍳 [Codex 1/4 · feature-x] 初版出锅，但单测还差 1 个边界（未偏离基线）→ 已递上报错，自动回炉第 2 轮！`
    - Verified pass: `👏 [Codex · feature-x] 漂亮！diff 干净、单测全绿，给这位工蜂鼓个掌！`
    - Escalate: `🙋 [Codex · feature-x] 停下请示大老板（已跑 2/4 轮）：这里有业务口径分歧，请拍板 A 还是 B。`

### Independent Verification Gate & Capped 2-Round Review

Never relay Codex's claims blindly:
- **After implementation**: check `codex_scope_gate` (if `--allow-path` was used), confirm acceptance tests were not weakened/tampered with, read every diff, re-run tests, and check raw artifacts (hashes, logs, receipts) yourself before reporting success.
- **After research/review**: spot-check cited `file:line` references (or read the on-disk report in `evidence_refs`).
- **Independent Review (hard cap: 2 rounds max)**:
  - Always use `--mode review` (fresh ephemeral `sol` `high`, hard-locked `read-only`) on the diff — never resume the coding session.
  - Restrict findings to **Blocker / Major issues only** (logic bugs, wrong data definitions, edge-case crashes, security/data-loss risks). Explicitly forbid style/formatting nitpicks.
  - Fix valid Blocker/Major issues and re-check at most once (**max 2 rounds total**). If disagreements remain after round 2, stop looping and present concise tradeoffs to the user.
- **Speak in your own voice**: translate verified outcomes cleanly for the user — never paste raw Codex chatter.

## 7. Harness Self-Evolution (Human-in-the-Loop)

Evolve this harness deliberately instead of silently bloating rules:
- Record real friction when a run fails due to a harness gap (CLI flag change, repeated worker failure mode, missing gate).
- When the same friction recurs **>= 2 times** (or exposes a concrete bug), prefer hardening scripts/schema/verification gates over adding verbose prompt prose.
- Never silently rewrite `SKILL.md` or scripts — propose a surgical diff to the user, apply only after approval, and re-verify.
- Prune obsolete workarounds once upstream CLI or models no longer need them.
