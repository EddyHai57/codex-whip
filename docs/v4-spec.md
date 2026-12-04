# codex-whip v4 Spec (converged after Astra review + Claude Code review)

Edit ONLY: `skills/codex-whip/scripts/run_codex.sh`, `skills/codex-whip/SKILL.md`, `README.md`, `README_zh.md`, `tests/` (new).
Constraint: `run_codex.sh` must stay compatible with macOS `/bin/bash` 3.2 (no associative arrays, no `${var,,}`, no `mapfile`).
Out of scope this round: `run_codex.ps1` (no pwsh to verify; README notes "PS1 not yet synced to v4"), `watch_codex.sh`, `open_codex.sh`, `install.sh`, `rules/`, `resources/`, ledger format.

## A. Network defaults (Codex 0.173: `exec` has no `--search` flag; use `-c web_search=...`)
1. `--mode run` (incl. resume): default pass `-c 'web_search="live"'` AND `-c 'sandbox_workspace_write.network_access=true'`.
2. `--no-search`: pass `-c 'web_search="disabled"'` instead (network stays on).
3. `--offline`: explicitly pass `-c 'sandbox_workspace_write.network_access=false'` AND `-c 'web_search="disabled"'`; reject combining with `--yolo` or `--remote` (exit 2).
4. `--search` stays as explicit opt-in flag (mainly for review); stop putting `--search` before `exec`.
5. `--mode review`: keep `-s read-only --ephemeral`; default `web_search="disabled"` unless `--search`; reject combining with `--persist --worktree --resume --yolo --offline --no-search --remote --delete --archive --cleanup-all` (exit 2).
6. Header prints `codex_search=live|disabled` and `codex_network=on|off|yolo` reflecting what was actually passed.

## B. Resume fixes
1. Reject `--resume` + `--worktree` early (exit 2).
2. Resolve `--resume <name>` strictly via ledger (exact label, then unique substring). If not found and not a UUID → exit 2 with clear error (never pass an unknown name through to codex). UUID input still allowed.
3. Non-yolo resume: pass `-c 'sandbox_mode="workspace-write"'` plus network/search flags per A (flags are recomputed from this invocation; nothing is inherited from the ledger).
4. (Round-2 review) Resume argv is `codex exec -C <workdir> resume ... -- <uuid> <prompt>`: Codex 0.173 otherwise keeps the session's saved cwd, and `--` stops prompts starting with `-`/`---` being parsed as options. UUIDs are lower-cased before ledger lookup.
(Dropped vs. earlier draft: new ledger columns — review runs are always ephemeral, so no read-only persisted session can be escalated.)

## A'. Live-smoke correction
`-c web_search="disabled"` alone does NOT stop searching: Codex searches through the ChatGPT apps MCP (`codex_apps/search_service`). Whenever search is disabled (review default, `--no-search`, `--offline`) the wrapper also passes `--disable apps` (verified live: worker reports no search tool). Side effect: ChatGPT apps/connectors are off for that run.

## C. Scope Gate path bug
Replace every `.lstrip("./")` path normalization with a helper that only strips a leading `./` prefix (so `.env`, `.config` keep their dot). Allow-path normalization: strip leading `./` and trailing `/` only.

## D. Generic remote boundary (`--remote <name>`, `--remote-ro <abs>`)
1. Load `${CODEX_WHIP_HOME:-$HOME/.codex-whip}/remotes/<name>.json` with keys: `host` (req), `rw_roots` (req, non-empty abs list), `ro_roots` (abs list), `max_gpus` (int, optional), `notes` (optional). Validate: abs paths, no `..`, no rw/ro overlap (path-prefix check on `/` boundaries). Missing/invalid → exit 2.
2. `--remote-ro <abs>` repeatable, appended to `ro_roots` for this run only (same validation).
3. Prepend a concise "Remote Boundary Contract" block to PROMPT: host; RW_ROOTS (read/write/delete only here; keep HF_HOME/TORCH_HOME/TMPDIR inside); RO_ROOTS (read only, never modify/create/delete); everything else off-limits; GPU etiquette (nvidia-smi first, idle GPUs only, set CUDA_VISIBLE_DEVICES, ≤ max_gpus, never broad `pkill`/`killall`, only stop processes/tmux sessions tagged `codex-<label>`); edit code locally, sync to RW_ROOTS, never `rsync --delete` on parent dirs; on needing sudo / outside paths / no free GPU / disk cleanup → return status "ask". State plainly it is a collaboration contract, not kernel isolation.
4. Header prints `codex_remote=<name>`.

## E. Observed remote command summary
After run (when network is on or yolo), scan the raw log's exec command lines for `ssh`/`scp`/`rsync`/`sftp`, dedupe, write `${RUN_DIR}/remote_audit.log`; header prints `codex_remote_cmds_observed=<N>` and `codex_remote_audit=<path>` (only when N>0 or `--remote` set). Name it "observed", not a guarantee.

## F. Docs
`SKILL.md` §2: document A–E concisely (honest limits). README / README_zh: short bullet + example for `--remote`, note PS1 not yet synced.
