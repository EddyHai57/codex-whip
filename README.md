# codex-whip

English | [中文文档](./README_zh.md)

**Tame the OpenAI Codex CLI into a silent, schema-locked execution worker for Google Antigravity & Claude Code.**

> Use your primary agent (**Gemini 4 Neon** or **Claude Opus**) to plan, verify, and talk to you — whip **Codex (`gpt-6.2-sol` / `gpt-6.3-astra`)** to burn your Pro quota on heavy coding, deep research, and capped read-only reviews, without its rambling prose polluting your main conversation.

---

## Why `codex-whip`?

If you subscribe to Codex Pro alongside Antigravity or Claude Code, you've probably hit these exact frustrations:
- **Passive skills get forgotten** — your primary agent keeps typing bulk code itself unless you explicitly remind it to call Codex every turn.
- **Verbose / rambling output** from Codex pollutes your main agent's context window.
- **Noisy history bloat** — automated runs clutter your Codex CLI/App conversation sidebar.
- **Context rot vs. rework** — one-off calls lose memory during a multi-step milestone, while endless sessions degrade.
- **Out-of-scope edits & review ping-pong** — workers wander outside assigned files, or reviewers nitpick formatting forever.
- **Heavy frameworks** — you don't want a persistent daemon or database just to delegate tasks to `codex exec`.

`codex-whip` solves all of them with **zero background servers** and a **native Antigravity Plugin (toggleable in Settings) + shared Claude Code Skill + portable shell/PowerShell scripts + strict JSON Schema**.

---

## Architecture

```mermaid
flowchart LR
    U["You (Goal & Sign-off)"] --> M["Main Agent (Antigravity / Claude Code)"]
    R["Always-On Routing Rule (rules/AGENTS.md)"] -.-> M
    M -->|"1. Brief + --allow-path / --image / --search"| W["run_codex.sh / .ps1"]
    W -->|"2. workspace-write / --worktree / --mode review"| C["Codex CLI (Sol / Astra)"]
    C -->|"Raw verbose stream"| L["/tmp/codex-whip-latest.log (Side Terminal tail -F)"]
    C -->|"3. --output-schema (6-field JSON) + Scope Gate"| M
    M -->|"4. Independent Verification (git diff + tests)"| V["Capped 2-Round Review (--mode review, read-only Sol)"]
    V -->|"5. Cleanup (--delete) & Clean Summary"| U
```

---

## Key Features

- **Default Auto-Routing (Toggleable Plugin)**: Ships as a native **Antigravity Plugin** (`plugin.json` + ~14-line `rules/AGENTS.md` + `skills/codex-whip/SKILL.md`), **enabled by default** so Antigravity automatically delegates substantial implementation, heavy research, and independent reviews to Codex once plans are clear — and you can flip it ON/OFF anytime in **Antigravity Settings → Plugins**.
- **Network and search (Bash)**. Run mode defaults to live web search and shell network access. `--no-search` disables search, and `--offline` disables both. Review uses `-s read-only --ephemeral` with live search available via `--search`.
- **Remote profiles (`--remote`)**. Load a JSON profile from `${CODEX_WHIP_HOME:-$HOME/.codex-whip}/remotes/` to give Codex a remote collaboration contract and report commands observed in its log. The contract provides no kernel isolation.
- **Pointer-First Thin Briefs (`--context-file`)**: Pass existing `plan.md` / design docs via repeatable `--context-file <path>` instead of copying thousands of words into a single tool call — preventing 90–110s proxy SSE stream resets while letting Codex read files directly from disk.
- **Dirty-Repo Safe Git Scope Gate (`--allow-path`)**: Pass repeatable repo-relative file/directory prefixes; the wrapper fingerprints pre-existing dirty files before launch and only audits paths newly created or modified during this run (plus `HEAD` stability) — failing with exit code `3` and `codex_scope_gate=VIOLATION` on any out-of-scope touch without false positives on dirty working trees.
- **Parallel-Safe Live Logs**: Every named run exposes an isolated symlink `/tmp/codex-whip-<label>.log` alongside `/tmp/codex-whip-latest.log`, so multiple side terminals can `tail -F` parallel Codex tasks without clobbering each other.
- **Context-Pollution Proof**: Raw Codex stdout/stderr streams to `/tmp/codex-whip-latest.log` (watch live in a side terminal via `tail -F`), while your main agent receives **only** a strict 6-field JSON receipt (`status`, `summary`, `files_changed`, `checks`, `evidence_refs`, `risks_or_open_questions`).
- **Dual-Orchestrator Shared Ledger**: Antigravity and Claude Code share `~/.codex-whip/sessions.tsv`. Start a named milestone (`--label auth-v2`) in Antigravity, switch to Claude Code, and resume `"auth-v2"` by name — no UUID copy-pasting.
- **Safe Isolation (`--worktree`) & Non-Blocking Background Dispatch**: Run quick tasks synchronously, or fire long jobs in native background mode (Antigravity `WaitMsBeforeAsync: 500` / Claude Code `run_in_background`) paired with `--worktree` so you can keep discussing with your main agent without waiting or write conflicts.
- **Built-in Guardrails & Telemetry**: Process-group `--timeout` (default `600s`, exit `124`), `codex_duration_sec` & `codex_tokens` per run, repeatable `--image` forwarding, one-command interactive takeover (`open_codex.sh` / `open_codex.ps1`), and `--delete` / `--cleanup-all` session cleanup.
- **Cross-Platform**. macOS / Linux use Bash and Python 3. Windows uses PowerShell with a non-admin junction install. PS1 has yet to sync to v4.

---

## Quick Start

### Prerequisites
- Local [OpenAI Codex CLI](https://github.com/openai/codex) installed and signed in (auto-detected from `PATH`, macOS ChatGPT Desktop bundle, or `CODEX_BIN`).
- Google Antigravity and/or Claude Code.

### Install (macOS / Linux)

```bash
git clone https://github.com/EddyHai57/codex-whip.git
cd codex-whip
./install.sh          # Antigravity Plugin (~/.gemini/config/plugins/codex-whip) + Claude Code Skill
# or pick one: ./install.sh --antigravity  |  ./install.sh --claude
```

### Install (Windows PowerShell)

```powershell
git clone https://github.com/EddyHai57/codex-whip.git
cd codex-whip
.\install.ps1         # non-admin directory junctions for Antigravity Plugin + Claude Code Skill
# or pick one: .\install.ps1 -Antigravity  |  .\install.ps1 -Claude
```

*(Optional for Claude Code auto-routing: copy [`rules/AGENTS.md`](./rules/AGENTS.md) into `~/.claude/CLAUDE.md`.)*

### Watch Live Output in a Side Terminal (Optional)

- **macOS / Linux**:
  ```bash
  tail -F /tmp/codex-whip-latest.log
  ```
- **Windows PowerShell**:
  ```powershell
  Get-Content "$env:TEMP\codex-whip-latest.log" -Wait
  ```

---

## Usage Examples

Once installed, just talk naturally in Antigravity (or Claude Code):

- **Default auto-delegation**: Discuss the plan with Neon/Opus and say *"Looks good, go ahead"* — your main agent automatically writes a structured brief and dispatches Codex (or say *"edit this yourself"* to override).
- **Resume by name across chats/tools**: *"Continue the `billing-v2` Codex session and implement the retry logic we agreed on."*
- **Heavy debugging with Astra + screenshot**: *"Send this screenshot to Astra (`xhigh`) and find why the chart layout breaks."*
- **Isolated background refactor**: *"Kick this refactor to Codex in the background with `--worktree` and `--allow-path src/pipeline`, let's keep designing the next module."*
- **Take over interactively**: *"Open the `billing-v2` Codex session in Terminal."*
- **Clean up**: *"Milestone verified — delete `billing-v2`"* or *"Clean up all tracked Codex sessions."*

### Direct CLI Reference (`run_codex.sh`)

```bash
# Scoped milestone run with thin brief + context pointer (default: gpt-6.2-sol, effort=high)
./skills/codex-whip/scripts/run_codex.sh --cd /path/to/repo \
  --persist --label "auth-v2" --context-file docs/plan.md \
  --allow-path src/auth --prompt-file /tmp/codex-brief-auth-v2.md

# Hard-locked read-only independent code review
./skills/codex-whip/scripts/run_codex.sh --cd /path/to/repo \
  --mode review --prompt-file /tmp/review-brief.md

# Live web research with Codex
./skills/codex-whip/scripts/run_codex.sh --cd /tmp \
  --mode review --search --prompt-file /tmp/research-brief.md

# Use the lab profile (remotes/lab.json) with one extra read-only path
./skills/codex-whip/scripts/run_codex.sh --remote lab --remote-ro /data/shared \
  --prompt-file /tmp/remote-brief.md

# Resume by name (exact or unique substring; auto-restores workdir)
./skills/codex-whip/scripts/run_codex.sh --resume "auth-v2" --prompt-file /tmp/followup.md

# Inspect & clean tracked sessions
./skills/codex-whip/scripts/run_codex.sh --list-sessions
./skills/codex-whip/scripts/run_codex.sh --delete "auth-v2"
./skills/codex-whip/scripts/run_codex.sh --cleanup-all

# Open interactive Codex TUI in Terminal (or copy command with --copy)
./skills/codex-whip/scripts/open_codex.sh --session "auth-v2"
./skills/codex-whip/scripts/open_codex.sh --session "auth-v2" --copy
```

---

## Harness Design Principles

1. **Hard constraints beat polite prompts**: Don't just ask Codex to "be brief and stay in scope" — lock output with `--output-schema`, lock reviews with `--mode review` (`-s read-only`), check touched files with `--allow-path`, isolate edits with `--worktree`, and enforce OS process-group timeouts.
2. **Evidence over claims**: The orchestrator never trusts a worker's summary blindly; it verifies real `git diff`, test exits, and `file:line` citations.
3. **Human-in-the-loop self-evolution**: Never let agents silently rewrite their own harness rules (which causes bloat and self-weakening gates). Capture real failures, promote recurring friction (≥ 2x) into script/schema gates, get human approval, re-test, and prune obsolete rules.

---

## License

[MIT](./LICENSE) © 2026 EddyHai57
