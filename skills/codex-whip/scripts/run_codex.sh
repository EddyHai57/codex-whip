#!/usr/bin/env bash
set -euo pipefail

resolve_codex_bin() {
  if [[ -n "${CODEX_BIN:-}" && -x "${CODEX_BIN}" ]]; then
    printf '%s\n' "${CODEX_BIN}"
    return 0
  fi
  if command -v codex >/dev/null 2>&1; then
    command -v codex
    return 0
  fi
  local mac_app_bin="/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
  if [[ -x "$mac_app_bin" ]]; then
    printf '%s\n' "$mac_app_bin"
    return 0
  fi
  echo "Error: Codex CLI not found. Put 'codex' in PATH, install ChatGPT Desktop, or set CODEX_BIN." >&2
  return 127
}

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCHEMA_PATH="${SCRIPT_DIR}/../resources/result.schema.json"
STATE_DIR="${CODEX_WHIP_HOME:-$HOME/.codex-whip}"
LEDGER_PATH="${STATE_DIR}/sessions.tsv"
LATEST_LOG_LINK="/tmp/codex-whip-latest.log"

WORKDIR="$(pwd)"
WORKDIR_EXPLICIT=0
MODE="run"
MODEL="${CODEX_WHIP_DEFAULT_MODEL:-gpt-6.2-sol}"
EFFORT="${CODEX_WHIP_DEFAULT_EFFORT:-high}"
SERVICE_TIER="${CODEX_WHIP_SERVICE_TIER:-}"
TIMEOUT_SEC="${CODEX_WHIP_TIMEOUT:-600}"
SEARCH=0
NO_SEARCH=0
OFFLINE=0
YOLO=0
WORKTREE=0
PERSIST=0
RESUME_REF=""
DELETE_REF=""
ARCHIVE_REF=""
LIST_SESSIONS=0
CLEANUP_ALL=0
LABEL="-"
PROMPT=""
PROMPT_FILE=""
OUT_FILE=""
REMOTE_NAME=""
REMOTE_RO_ROOTS=()
IMAGES=()
CONTEXT_FILES=()
ALLOW_PATHS=()

usage() {
  cat <<'EOF'
Usage: run_codex.sh [OPTIONS]
  --cd <dir>                Working directory for Codex (default: current dir; auto-restored on named resume)
  --mode <run|review>       Execution mode: run (default, workspace-write) | review (hard-locked read-only + ephemeral)
  --model <name>            sol | astra | exact model id (default: gpt-6.2-sol)
  --effort <level>          low | medium | high | xhigh (default: high)
  --fast                    Force Fast / priority service tier (-c service_tier="priority")
  --no-fast                 Disable Fast mode (-c service_tier="standard")
  --service-tier <tier>     Explicit service_tier override (priority | fast | standard | flex | inherit)
  --timeout <sec>           Kill run after N seconds, exit 124 (default: 600; 0 = no limit)
  --search                  Enable live web search (already on in run mode)
  --no-search               Disable web search while keeping workspace network access on (run only)
  --offline                 Disable web search and workspace network access (run only)
  --remote <name>           Add a remote contract from CODEX_WHIP_HOME/remotes/<name>.json
  --remote-ro <abs>         Add a read-only remote root for this run (repeatable, requires --remote)
  --prompt <text>           Inline prompt text
  --prompt-file <path>      Read prompt from file (preferred for structured briefs)
  --context-file <path>     Existing plan/spec/doc path for Codex to read from disk (repeatable; keeps brief thin)
  --image <path>            Attach an image file (repeatable)
  --allow-path <rel-path>   Allowed repo-relative file/dir prefix (repeatable; baseline-diff Git Scope Gate, exit 3 on violation)
  --out <path>              Write final JSON message to this path
  --persist                 Persist session so it can be resumed within the same milestone
  --label <name>            Human-readable name recorded in sessions.tsv for persisted sessions
  --resume <uuid|name>      Resume an existing persisted session by UUID or ledger label name
  --delete <uuid|name>      Permanently delete a saved Codex session by UUID or ledger label name
  --archive <uuid|name>     Archive a saved Codex session by UUID or ledger label name
  --list-sessions           List active persisted sessions tracked in sessions.tsv
  --cleanup-all             Delete all persisted sessions tracked in sessions.tsv
  --worktree                Run in an isolated managed Git worktree (implies --persist)
  --yolo                    Use --dangerously-bypass-approvals-and-sandbox instead of workspace-write
  -h, --help                Show this help

Environment variables:
  CODEX_BIN                 Explicit path to codex executable
  CODEX_WHIP_HOME           Directory for sessions.tsv and remote profiles (default: ~/.codex-whip)
  CODEX_WHIP_DEFAULT_MODEL  Default model id (default: gpt-6.2-sol)
  CODEX_WHIP_DEFAULT_EFFORT Default reasoning effort (default: high)
  CODEX_WHIP_SERVICE_TIER   Default service_tier override (empty = inherit ~/.codex/config.toml)
  CODEX_WHIP_TIMEOUT        Default timeout in seconds (default: 600)
EOF
}

is_uuid() {
  [[ "$1" =~ ^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$ ]]
}

validate_allow_path() {
  local p="$1"
  if [[ -z "$p" || "$p" == /* || "$p" == *".."* ]]; then
    echo "Error: --allow-path must be a clean repo-relative path (no leading '/' or '..'): ${p}" >&2
    return 2
  fi
}

resolve_session_ref() {
  local ref="$1"
  local action="$2"

  if is_uuid "$ref"; then
    ref="$(printf '%s' "$ref" | tr 'A-F' 'a-f')"
    local rec_dir=""
    if [[ -s "$LEDGER_PATH" ]]; then
      rec_dir="$(awk -F'\t' -v id="$ref" '$2 == id { print $3; exit }' "$LEDGER_PATH" || true)"
    fi
    printf '%s\t%s\n' "$ref" "$rec_dir"
    return 0
  fi

  if [[ -s "$LEDGER_PATH" ]]; then
    local matches
    matches="$(python3 - "$LEDGER_PATH" "$ref" <<'PY'
import sys
ledger_path, query = sys.argv[1], sys.argv[2].strip().lower()
if not query:
    sys.exit(0)
rows = []
with open(ledger_path, "r", encoding="utf-8") as f:
    for line in f:
        line = line.rstrip("\r\n")
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) >= 5:
            rows.append(parts)

exact = [r for r in rows if r[4].strip().lower() == query]
chosen = exact if exact else [r for r in rows if query in r[4].strip().lower()]

if len(chosen) == 1:
    print(f"OK\t{chosen[0][1]}\t{chosen[0][2]}")
elif len(chosen) > 1:
    print("AMBIGUOUS")
    for r in chosen:
        print("\t".join(r))
else:
    print("NONE")
PY
)"
    local header="${matches%%$'\n'*}"
    if [[ "$header" == OK$'\t'* ]]; then
      printf '%s\n' "${header#OK$'\t'}"
      return 0
    elif [[ "$header" == "AMBIGUOUS" ]]; then
      echo "Error: ambiguous session name '${ref}'. Matching sessions in ledger:" >&2
      printf '%s\n' "$matches" | tail -n +2 >&2
      echo "Pass an exact label or UUID." >&2
      return 2
    fi
  fi

  if [[ "$action" != "archive" ]]; then
    echo "Error: session '${ref}' not found in ${LEDGER_PATH}. Pass a ledger label or UUID." >&2
    return 2
  fi

  printf '%s\t\n' "$ref"
  return 0
}

ledger_remove() {
  local target_id="$1"
  [[ -f "$LEDGER_PATH" ]] || return 0
  local tmp_file
  tmp_file="$(mktemp /tmp/codex-whip-ledger.XXXXXX)"
  awk -F'\t' -v id="$target_id" '$2 != id' "$LEDGER_PATH" > "$tmp_file" || true
  mv "$tmp_file" "$LEDGER_PATH"
}

ledger_add() {
  local sid="$1"
  local wdir="$2"
  local mode="$3"
  local note="$4"
  [[ -n "$sid" ]] || return 0
  mkdir -p "$STATE_DIR"
  note="$(printf '%s' "$note" | tr '\t\r\n' '   ')"
  ledger_remove "$sid"
  printf '%s\t%s\t%s\t%s\t%s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$sid" "$wdir" "$mode" "$note" >> "$LEDGER_PATH"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --cd)
      WORKDIR="$2"; WORKDIR_EXPLICIT=1; shift 2 ;;
    --mode)
      MODE="$2"; shift 2 ;;
    --model)
      case "$2" in
        sol) MODEL="gpt-6.2-sol" ;;
        astra) MODEL="gpt-6.2-astra" ;;
        *) MODEL="$2" ;;
      esac
      shift 2 ;;
    --effort)
      EFFORT="$2"; shift 2 ;;
    --fast)
      SERVICE_TIER="priority"; shift ;;
    --no-fast)
      SERVICE_TIER="standard"; shift ;;
    --service-tier)
      if [[ "$2" == "inherit" ]]; then SERVICE_TIER=""; else SERVICE_TIER="$2"; fi
      shift 2 ;;
    --timeout)
      TIMEOUT_SEC="$2"; shift 2 ;;
    --search)
      SEARCH=1; shift ;;
    --no-search)
      NO_SEARCH=1; shift ;;
    --offline)
      OFFLINE=1; shift ;;
    --remote|--remote-ro|--resume)
      if [[ -z "${2:-}" || "$2" == --* ]]; then
        echo "Error: $1 requires a non-empty argument." >&2
        exit 2
      fi
      case "$1" in
        --remote) REMOTE_NAME="$2" ;;
        --remote-ro) REMOTE_RO_ROOTS+=("$2") ;;
        --resume) RESUME_REF="$2" ;;
      esac
      shift 2 ;;
    --prompt)
      PROMPT="$2"; shift 2 ;;
    --prompt-file)
      PROMPT_FILE="$2"; shift 2 ;;
    --context-file)
      CONTEXT_FILES+=("$2"); shift 2 ;;
    --image)
      IMAGES+=("$2"); shift 2 ;;
    --allow-path)
      validate_allow_path "$2"
      ALLOW_PATHS+=("$2"); shift 2 ;;
    --out)
      OUT_FILE="$2"; shift 2 ;;
    --persist)
      PERSIST=1; shift ;;
    --label)
      LABEL="$2"; shift 2 ;;
    --delete)
      DELETE_REF="$2"; shift 2 ;;
    --archive)
      ARCHIVE_REF="$2"; shift 2 ;;
    --list-sessions)
      LIST_SESSIONS=1; shift ;;
    --cleanup-all)
      CLEANUP_ALL=1; shift ;;
    --worktree)
      WORKTREE=1; PERSIST=1; shift ;;
    --yolo)
      YOLO=1; shift ;;
    -h|--help)
      usage; exit 0 ;;
    *)
      echo "Unknown argument: $1" >&2
      usage >&2
      exit 2 ;;
  esac
done

if [[ "$MODE" != "run" && "$MODE" != "review" ]]; then
  echo "Error: --mode must be 'run' or 'review' (got '${MODE}')." >&2
  exit 2
fi

if [[ "$MODE" == "review" ]]; then
  if [[ "$PERSIST" -eq 1 || "$WORKTREE" -eq 1 || -n "$RESUME_REF" || "$YOLO" -eq 1 ||
        "$OFFLINE" -eq 1 || "$NO_SEARCH" -eq 1 || -n "$REMOTE_NAME" ||
        -n "$DELETE_REF" || -n "$ARCHIVE_REF" || "$CLEANUP_ALL" -eq 1 ]]; then
    echo "Error: --mode review is read-only & ephemeral (cannot combine with --persist, --worktree, --resume, --yolo, --offline, --no-search, --remote, --delete, --archive, or --cleanup-all)." >&2
    exit 2
  fi
fi

if [[ "$OFFLINE" -eq 1 && ( "$YOLO" -eq 1 || -n "$REMOTE_NAME" ) ]]; then
  echo "Error: --offline cannot combine with --yolo or --remote." >&2
  exit 2
fi
if [[ -n "$RESUME_REF" && "$WORKTREE" -eq 1 ]]; then
  echo "Error: --resume cannot combine with --worktree." >&2
  exit 2
fi
if [[ "${#REMOTE_RO_ROOTS[@]}" -gt 0 && -z "$REMOTE_NAME" ]]; then
  echo "Error: --remote-ro requires --remote." >&2
  exit 2
fi
if [[ -n "$REMOTE_NAME" && ! "$REMOTE_NAME" =~ ^[A-Za-z0-9._-]+$ ]]; then
  echo "Error: --remote profile names must match [A-Za-z0-9._-]+." >&2
  exit 2
fi

if [[ "$LIST_SESSIONS" -eq 1 ]]; then
  if [[ ! -s "$LEDGER_PATH" ]]; then
    echo "(no active tracked sessions)"
    exit 0
  fi
  printf 'TIMESTAMP\tSESSION_ID\tWORKDIR\tMODE\tLABEL\n'
  cat "$LEDGER_PATH"
  exit 0
fi

if [[ "$CLEANUP_ALL" -eq 1 ]]; then
  CODEX_BIN="$(resolve_codex_bin)"
  if [[ ! -s "$LEDGER_PATH" ]]; then
    echo "No active tracked sessions to clean up."
    exit 0
  fi
  FAILED=0
  DELETED=0
  while IFS=$'\t' read -r _ts sid _wdir _mode _note; do
    [[ -n "$sid" ]] || continue
    if "$CODEX_BIN" delete --force "$sid"; then
      ledger_remove "$sid"
      DELETED=$((DELETED + 1))
    else
      FAILED=$((FAILED + 1))
    fi
  done < <(cat "$LEDGER_PATH")
  echo "cleanup_deleted=${DELETED} cleanup_failed=${FAILED}"
  [[ "$FAILED" -eq 0 ]]
  exit $?
fi

if [[ -n "$DELETE_REF" ]]; then
  CODEX_BIN="$(resolve_codex_bin)"
  RESOLVED="$(resolve_session_ref "$DELETE_REF" delete)"
  DELETE_ID="${RESOLVED%%$'\t'*}"
  "$CODEX_BIN" delete --force "$DELETE_ID"
  ledger_remove "$DELETE_ID"
  exit 0
fi

if [[ -n "$ARCHIVE_REF" ]]; then
  CODEX_BIN="$(resolve_codex_bin)"
  RESOLVED="$(resolve_session_ref "$ARCHIVE_REF" archive)"
  ARCHIVE_ID="${RESOLVED%%$'\t'*}"
  "$CODEX_BIN" archive "$ARCHIVE_ID"
  ledger_remove "$ARCHIVE_ID"
  exit 0
fi

if ! [[ "$TIMEOUT_SEC" =~ ^[0-9]+$ ]]; then
  echo "Error: --timeout must be a non-negative integer (seconds)." >&2
  exit 2
fi

if [[ -n "$PROMPT_FILE" && -n "$PROMPT" ]]; then
  echo "Error: specify either --prompt or --prompt-file, not both." >&2
  exit 2
fi

if [[ -n "$PROMPT_FILE" ]]; then
  if [[ ! -f "$PROMPT_FILE" ]]; then
    echo "Error: prompt file not found: $PROMPT_FILE" >&2
    exit 2
  fi
  PROMPT="$(cat "$PROMPT_FILE")"
fi

if [[ -z "$PROMPT" ]]; then
  echo "Error: empty prompt. Pass --prompt or --prompt-file." >&2
  exit 2
fi

for img in "${IMAGES[@]+"${IMAGES[@]}"}"; do
  if [[ ! -f "$img" ]]; then
    echo "Error: image file not found: $img" >&2
    exit 2
  fi
done

RESUME_ID=""
if [[ -n "$RESUME_REF" ]]; then
  RESOLVED="$(resolve_session_ref "$RESUME_REF" resume)"
  RESUME_ID="${RESOLVED%%$'\t'*}"
  if ! is_uuid "$RESUME_ID"; then
    echo "Error: session '${RESUME_REF}' resolved to an invalid UUID in the ledger." >&2
    exit 2
  fi
  RECORDED_DIR="${RESOLVED#*$'\t'}"
  if [[ "$WORKDIR_EXPLICIT" -eq 0 && -n "$RECORDED_DIR" && -d "$RECORDED_DIR" ]]; then
    WORKDIR="$RECORDED_DIR"
  fi
  if [[ "$WORKDIR" != /* ]]; then
    WORKDIR="$(cd "./$WORKDIR" && pwd)"
  fi
fi

if [[ "${#CONTEXT_FILES[@]}" -gt 0 ]]; then
  CTX_HEADER="[Context Files — read these directly from disk before acting; not pasted inline]"
  for cf in "${CONTEXT_FILES[@]}"; do
    if [[ -f "$cf" ]]; then
      CTX_HEADER+=$'\n'"- ${cf}"
    elif [[ "$cf" != /* && -f "${WORKDIR}/${cf}" ]]; then
      CTX_HEADER+=$'\n'"- ${cf}"
    else
      echo "Error: context file not found: $cf" >&2
      exit 2
    fi
  done
  PROMPT="${CTX_HEADER}"$'\n'"---"$'\n'"${PROMPT}"
fi

RUN_DIR="$(mktemp -d /tmp/codex-whip.XXXXXX)"
RUN_KEY="$(basename "$RUN_DIR")"
DISPLAY_LABEL="$LABEL"
if [[ "$DISPLAY_LABEL" == "-" && -n "$RESUME_REF" ]]; then
  DISPLAY_LABEL="$RESUME_REF"
fi
if [[ "$DISPLAY_LABEL" == "-" ]]; then
  DISPLAY_LABEL="$RUN_KEY"
fi

REMOTE_AUDIT_CMDS_JSON='[]'
if [[ -n "$REMOTE_NAME" ]]; then
  if ! REMOTE_PROFILE_OUTPUT="$(python3 - "${STATE_DIR}/remotes/${REMOTE_NAME}.json" "$RUN_KEY" "$DISPLAY_LABEL" "${REMOTE_RO_ROOTS[@]+"${REMOTE_RO_ROOTS[@]}"}" <<'PY'
import json, posixpath, re, sys

profile_path, run_id, label, *extra_ro = sys.argv[1:]

def validate_roots(roots, field):
    if not isinstance(roots, list):
        raise ValueError(f"{field} must be a list of absolute paths")
    normalized = []
    for root in roots:
        if (not isinstance(root, str) or not root.startswith("/") or
                ".." in root.split("/") or any(ord(c) < 32 for c in root)):
            raise ValueError(f"{field} requires absolute paths without '..' components or control characters")
        normalized.append("/" + posixpath.normpath(root).lstrip("/"))
    return normalized

def contains(parent, path):
    return path == parent or path.startswith(parent.rstrip("/") + "/")

try:
    with open(profile_path, encoding="utf-8") as f:
        profile = json.load(f)
    if not isinstance(profile, dict):
        raise ValueError("profile must be a JSON object")
    host = profile.get("host")
    if not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._@:/-]*", host):
        raise ValueError("host must match [A-Za-z0-9][A-Za-z0-9._@:/-]*")
    rw = validate_roots(profile.get("rw_roots"), "rw_roots")
    if not rw:
        raise ValueError("rw_roots must not be empty")
    ro = validate_roots(profile.get("ro_roots", []), "ro_roots")
    ro.extend(validate_roots(extra_ro, "--remote-ro"))
    if any(contains(w, r) or contains(r, w) for w in rw for r in ro):
        raise ValueError("rw_roots and ro_roots must not overlap")
    lock_file = None
    if "lock_file" in profile:
        lock_file = validate_roots([profile["lock_file"]], "lock_file")[0]
        if not any(lock_file != w and contains(w, lock_file) for w in rw) or any(contains(r, lock_file) for r in ro):
            raise ValueError("lock_file must be a file path strictly inside rw_roots and outside ro_roots")
    audit_commands = profile.get("audit_commands", [])
    if not isinstance(audit_commands, list) or len(audit_commands) > 64 or any(
        not isinstance(cmd, str) or len(cmd) > 64 or not re.fullmatch(r"[A-Za-z0-9._/-]+", cmd)
        or ".." in cmd.split("/") or cmd.startswith("/") or cmd.endswith("/")
        for cmd in audit_commands
    ):
        raise ValueError("audit_commands must be a list of at most 64 tokens (1–64 chars) matching [A-Za-z0-9._/-]+"
                         " without '..' components or leading/trailing '/'")
    max_gpus = profile.get("max_gpus")
    if "max_gpus" in profile and (type(max_gpus) is not int or max_gpus < 0):
        raise ValueError("max_gpus must be a non-negative integer")
    notes = profile.get("notes", "")
    if not isinstance(notes, str):
        raise ValueError("notes must be a string")
except (OSError, ValueError) as exc:
    sys.exit(f"Error: invalid remote profile {profile_path}: {exc}")

gpu_limit = f"use at most {max_gpus} GPU(s)" if max_gpus is not None else "use only the GPUs needed for the task"
print(json.dumps(audit_commands))
print(f"""Remote Boundary Contract
This prompt-level contract applies to cooperating codex-whip workers and provides no kernel isolation.
Host: {host}
RW_ROOTS: {json.dumps(rw)}. Read, write, and delete only within these roots, except for reads under RO_ROOTS. Keep HF_HOME, TORCH_HOME, and TMPDIR inside RW_ROOTS.
RO_ROOTS: {json.dumps(ro)}. Read only. Never modify, create, or delete here. All other remote paths are off-limits.
Run nvidia-smi first, use idle GPUs only, set CUDA_VISIBLE_DEVICES, and {gpu_limit}. Never use broad pkill or killall. Tag your processes and tmux sessions {json.dumps('codex-' + label)} and stop only those with that tag.
Perform only remote writes explicitly authorized in the brief.
Edit code locally, sync only to RW_ROOTS, and never use rsync --delete on parent directories.
Return status "ask" if you need sudo, a path outside the roots, a GPU when none is free, or disk cleanup.
For remote wrappers or commands outside audit visibility, report redacted operations, outcomes, and evidence pointers in checks. Never include raw credentials, tokens, or signed URLs in checks.""")
if notes:
    print("Profile notes:", json.dumps(notes))
if lock_file is not None:
    print(f"""
LOCK_FILE: {json.dumps(lock_file)} (owner run_id={json.dumps(run_id)}, label={json.dumps(label)}).
Before any other remote write, check LOCK_FILE. If absent, acquire it atomically with noclobber (set -C) and record run_id, label, and task. This is the sole allowed write without holding the lock.
Proceed with remote writes only when this run_id owns LOCK_FILE. If acquisition loses a race, check the existing owner. If the lock belongs to another run_id, its owner cannot be verified, or it appears stale, leave it untouched and return status: "ask" so the commander can verify remote jobs and explicitly authorize cleanup or takeover.
Hold LOCK_FILE while this run's remote writes or spawned remote background jobs are active. Release it only after confirming that this run still owns LOCK_FILE and all its remote writes and background jobs have finished.""")
PY
)"; then
    rmdir "$RUN_DIR"
    exit 2
  fi
  # The first line is the startup audit snapshot; the remaining lines are the prompt contract.
  REMOTE_AUDIT_CMDS_JSON="${REMOTE_PROFILE_OUTPUT%%$'\n'*}"
  REMOTE_CONTRACT="${REMOTE_PROFILE_OUTPUT#*$'\n'}"
  PROMPT="${REMOTE_CONTRACT}"$'\n\n'"${PROMPT}"
fi

CODEX_BIN="$(resolve_codex_bin)" || {
  CODEX_RC=$?
  rmdir "$RUN_DIR"
  exit "$CODEX_RC"
}
LOG_FILE="${RUN_DIR}/raw.log"
touch "$LOG_FILE"
ln -sfn "$LOG_FILE" "$LATEST_LOG_LINK"

LIVE_DIR="${CODEX_WHIP_LIVE_DIR:-/tmp/codex-whip-live}"
mkdir -p "$LIVE_DIR"
LIVE_META="${LIVE_DIR}/${RUN_KEY}.json"

LABEL_LOG_LINK=""
RAW_LOG_TAG="$LABEL"
if [[ "$RAW_LOG_TAG" == "-" && -n "$RESUME_REF" ]]; then
  RAW_LOG_TAG="$RESUME_REF"
fi
if [[ -n "$RAW_LOG_TAG" && "$RAW_LOG_TAG" != "-" ]]; then
  SAFE_LOG_TAG="$(printf '%s' "$RAW_LOG_TAG" | tr -c 'A-Za-z0-9._-' '-' | sed 's/^-*//;s/-*$//' | cut -c1-48)"
  if [[ -n "$SAFE_LOG_TAG" ]]; then
    LABEL_LOG_LINK="/tmp/codex-whip-${SAFE_LOG_TAG}.log"
    ln -sfn "$LOG_FILE" "$LABEL_LOG_LINK"
  fi
fi

BASELINE_HEAD=""
BASELINE_SNAPSHOT=""
if [[ "${#ALLOW_PATHS[@]}" -gt 0 ]]; then
  if git -C "$WORKDIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    BASELINE_HEAD="$(git -C "$WORKDIR" rev-parse HEAD 2>/dev/null || true)"
    if [[ "$WORKTREE" -eq 0 ]]; then
      BASELINE_SNAPSHOT="${RUN_DIR}/scope_baseline.json"
      python3 - "$WORKDIR" "$BASELINE_SNAPSHOT" <<'PY'
import hashlib, json, os, subprocess, sys

repo_dir, out_path = sys.argv[1], sys.argv[2]

def run_git(args):
    res = subprocess.run(["git", "-C", repo_dir] + args, capture_output=True)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.decode("utf-8", "replace").strip() or "git failed")
    return res.stdout

def strip_dot_prefix(path):
    return path[2:] if path.startswith("./") else path

def split_z(raw):
    return [strip_dot_prefix(item.decode("utf-8", "replace")) for item in raw.split(b"\x00") if item]

cached = set(split_z(run_git(["diff", "--cached", "--name-only", "--no-renames", "-z"])))
unstaged = set(split_z(run_git(["diff", "--name-only", "--no-renames", "-z"])))
untracked = set(split_z(run_git(["ls-files", "--others", "--exclude-standard", "-z"])))
dirty = cached | unstaged | untracked

staged_oids = {}
if cached:
    raw = run_git(["ls-files", "--stage", "-z", "--"] + sorted(cached))
    for entry in raw.split(b"\x00"):
        if not entry or b"\t" not in entry:
            continue
        meta, p = entry.split(b"\t", 1)
        parts = meta.decode("utf-8", "replace").split()
        if len(parts) >= 2:
            staged_oids[strip_dot_prefix(p.decode("utf-8", "replace"))] = parts[1]

def wt_fp(rel_path):
    full = os.path.join(repo_dir, rel_path)
    if not os.path.lexists(full):
        return ["missing", None]
    if os.path.islink(full):
        return ["symlink", os.readlink(full)]
    if os.path.isfile(full):
        h = hashlib.sha256()
        with open(full, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return ["file", h.hexdigest()]
    return ["other", None]

snapshot = {}
for p in sorted(dirty):
    if p in cached:
        st = staged_oids.get(p, "staged_deleted")
    else:
        st = None
    snapshot[p] = [st, wt_fp(p)]

with open(out_path, "w", encoding="utf-8") as f:
    json.dump(snapshot, f)
PY
    fi
  else
    echo "Error: --allow-path requires --cd to be inside a Git repository: ${WORKDIR}" >&2
    exit 2
  fi
fi

if [[ -z "$OUT_FILE" ]]; then
  OUT_FILE="${RUN_DIR}/result.json"
fi

SEARCH_MODE="live"
NETWORK_ENABLED="true"
NETWORK_MODE="on"
if [[ "$MODE" == "review" || "$OFFLINE" -eq 1 ]]; then
  NETWORK_ENABLED="false"
  NETWORK_MODE="off"
elif [[ "$YOLO" -eq 1 ]]; then
  NETWORK_MODE="yolo"
fi
if [[ "$OFFLINE" -eq 1 || "$NO_SEARCH" -eq 1 || ( "$MODE" == "review" && "$SEARCH" -eq 0 ) ]]; then
  SEARCH_MODE="disabled"
fi
NETWORK_ARGS=(-c "web_search=\"${SEARCH_MODE}\"" -c "sandbox_workspace_write.network_access=${NETWORK_ENABLED}")
if [[ "$SEARCH_MODE" == "disabled" ]]; then
  NETWORK_ARGS+=(--disable apps)
fi

CMD=("$CODEX_BIN")
if [[ -n "$RESUME_ID" ]]; then
  CMD+=(
    exec -C "$WORKDIR" resume
    --skip-git-repo-check
    -m "$MODEL"
    -c "model_reasoning_effort=\"${EFFORT}\""
    "${NETWORK_ARGS[@]}"
    --output-schema "$SCHEMA_PATH"
    -o "$OUT_FILE"
  )
  if [[ -n "$SERVICE_TIER" ]]; then
    CMD+=(-c "service_tier=\"${SERVICE_TIER}\"")
  fi
  for img in "${IMAGES[@]+"${IMAGES[@]}"}"; do
    CMD+=(-i "$img")
  done
  if [[ "$YOLO" -eq 1 ]]; then
    CMD+=(--dangerously-bypass-approvals-and-sandbox)
  else
    CMD+=(-c 'sandbox_mode="workspace-write"')
  fi
  CMD+=(-- "$RESUME_ID" "$PROMPT")
else
  CMD+=(
    exec
    --skip-git-repo-check
    --color never
    -m "$MODEL"
    -c "model_reasoning_effort=\"${EFFORT}\""
    "${NETWORK_ARGS[@]}"
    --cd "$WORKDIR"
    --output-schema "$SCHEMA_PATH"
    -o "$OUT_FILE"
  )
  if [[ -n "$SERVICE_TIER" ]]; then
    CMD+=(-c "service_tier=\"${SERVICE_TIER}\"")
  fi
  for img in "${IMAGES[@]+"${IMAGES[@]}"}"; do
    CMD+=(-i "$img")
  done
  if [[ "$WORKTREE" -eq 1 ]]; then
    CMD+=(--worktree)
  fi
  if [[ "$MODE" == "review" || "$PERSIST" -eq 0 ]]; then
    CMD+=(--ephemeral)
  fi
  if [[ "$MODE" == "review" ]]; then
    CMD+=(-s read-only)
  elif [[ "$YOLO" -eq 1 ]]; then
    CMD+=(--dangerously-bypass-approvals-and-sandbox)
  else
    CMD+=(-s workspace-write)
  fi
  CMD+=(-- "$PROMPT")
fi

START_TS="$(date +%s)"
python3 - "$LIVE_META" "$RUN_KEY" "$DISPLAY_LABEL" "$MODEL" "$EFFORT" "$MODE" "$LOG_FILE" "$OUT_FILE" "${LABEL_LOG_LINK:-}" "$WORKDIR" "$START_TS" <<'PY' >/dev/null 2>&1 || true
import json, os, sys
meta_path, run_key, label, model, effort, mode, log_file, out_file, label_log, workdir, start_ts = sys.argv[1:12]
data = {
    "run_id": run_key,
    "label": label,
    "model": model,
    "effort": effort,
    "mode": mode,
    "log_file": log_file,
    "result_file": out_file,
    "label_log": label_log,
    "workdir": workdir,
    "start_ts": int(start_ts),
    "pid": os.getppid(),
    "pid_role": "wrapper",
    "status": "running",
}
tmp = meta_path + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False)
os.replace(tmp, meta_path)
PY
set +e
python3 - "$WORKDIR" "$LOG_FILE" "$TIMEOUT_SEC" "${CMD[@]}" <<'PY'
import os, signal, subprocess, sys

workdir = sys.argv[1]
log_path = sys.argv[2]
timeout_sec = int(sys.argv[3])
cmd = sys.argv[4:]

with open(log_path, "wb") as log_f:
    proc = subprocess.Popen(
        cmd,
        cwd=workdir,
        stdin=subprocess.DEVNULL,
        stdout=log_f,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        rc = proc.wait(timeout=None if timeout_sec == 0 else timeout_sec)
        sys.exit(rc)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=3)
        except Exception:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                pass
        log_f.write(f"\n[codex-whip] TIMEOUT after {timeout_sec}s; process group terminated.\n".encode())
        sys.exit(124)
PY
RC=$?
set -e
END_TS="$(date +%s)"
DURATION_SEC=$((END_TS - START_TS))

SESSION_ID="$(grep -m1 '^session id:' "$LOG_FILE" | awk '{print $3}' || true)"
if [[ -z "$SESSION_ID" && -n "$RESUME_ID" ]]; then
  SESSION_ID="$RESUME_ID"
fi
CODEX_WORKDIR="$(grep -m1 '^workdir:' "$LOG_FILE" | sed 's/^workdir:[[:space:]]*//' | tr -d '\r' || true)"
TOKENS_USED="$(awk '/^tokens used$/{if (getline > 0) { gsub(/^[ \t\r]+|[ \t\r]+$/, ""); print; exit }}' "$LOG_FILE" || true)"

if [[ "$PERSIST" -eq 1 && -z "$RESUME_ID" && -n "$SESSION_ID" ]]; then
  LEDGER_MODE="persist"
  [[ "$WORKTREE" -eq 1 ]] && LEDGER_MODE="worktree"
  ledger_add "$SESSION_ID" "${CODEX_WORKDIR:-$WORKDIR}" "$LEDGER_MODE" "$LABEL"
fi

SCOPE_STATUS=""
SCOPE_DETAIL=""
if [[ "${#ALLOW_PATHS[@]}" -gt 0 && "$RC" -eq 0 ]]; then
  SCOPE_DIR="$WORKDIR"
  if [[ -z "$RESUME_ID" && -d "$CODEX_WORKDIR" ]]; then
    SCOPE_DIR="$CODEX_WORKDIR"
  fi
  set +e
  SCOPE_OUTPUT="$(python3 - "$SCOPE_DIR" "$BASELINE_HEAD" "${BASELINE_SNAPSHOT:-}" "${ALLOW_PATHS[@]}" <<'PY'
import hashlib, json, os, subprocess, sys

repo_dir = sys.argv[1]
baseline_head = sys.argv[2]
baseline_path = sys.argv[3]

def strip_dot_prefix(path):
    return path[2:] if path.startswith("./") else path

allow = [strip_dot_prefix(p).rstrip("/") for p in sys.argv[4:]]

def run_git(args):
    res = subprocess.run(["git", "-C", repo_dir] + args, capture_output=True)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.decode("utf-8", "replace").strip() or "git failed")
    return res.stdout

def split_z(raw):
    return [strip_dot_prefix(item.decode("utf-8", "replace")) for item in raw.split(b"\x00") if item]

def wt_fp(rel_path):
    full = os.path.join(repo_dir, rel_path)
    if not os.path.lexists(full):
        return ["missing", None]
    if os.path.islink(full):
        return ["symlink", os.readlink(full)]
    if os.path.isfile(full):
        h = hashlib.sha256()
        with open(full, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return ["file", h.hexdigest()]
    return ["other", None]

try:
    pre = {}
    if baseline_path and os.path.isfile(baseline_path):
        with open(baseline_path, "r", encoding="utf-8") as f:
            pre = json.load(f)

    cur_head = run_git(["rev-parse", "HEAD"]).decode("utf-8").strip()
    head_moved = bool(baseline_head and cur_head != baseline_head)

    cached = set(split_z(run_git(["diff", "--cached", "--name-only", "--no-renames", "-z"])))
    unstaged = set(split_z(run_git(["diff", "--name-only", "--no-renames", "-z"])))
    untracked = set(split_z(run_git(["ls-files", "--others", "--exclude-standard", "-z"])))
    dirty = cached | unstaged | untracked

    staged_oids = {}
    if cached:
        raw = run_git(["ls-files", "--stage", "-z", "--"] + sorted(cached))
        for entry in raw.split(b"\x00"):
            if not entry or b"\t" not in entry:
                continue
            meta, p = entry.split(b"\t", 1)
            parts = meta.decode("utf-8", "replace").split()
            if len(parts) >= 2:
                staged_oids[strip_dot_prefix(p.decode("utf-8", "replace"))] = parts[1]

    post = {}
    for p in sorted(dirty):
        st = staged_oids.get(p, "staged_deleted") if p in cached else None
        post[p] = [st, wt_fp(p)]
except Exception as e:
    print(f"ERROR\t{e}")
    sys.exit(3)

changed = sorted(p for p in (set(pre.keys()) | set(post.keys())) if pre.get(p) != post.get(p))

def is_allowed(path):
    for ap in allow:
        if path == ap or path.startswith(ap + "/"):
            return True
    return False

violations = sorted(p for p in changed if not is_allowed(p))
if head_moved or violations:
    reasons = []
    if head_moved:
        reasons.append(f"HEAD moved ({baseline_head[:8]} -> {cur_head[:8]})")
    if violations:
        reasons.append("out_of_scope=" + ",".join(violations))
    print("VIOLATION\t" + "; ".join(reasons))
    sys.exit(3)

print("PASS\tchanged=" + (",".join(changed) if changed else "none"))
PY
)"
  SCOPE_RC=$?
  set -e
  SCOPE_STATUS="${SCOPE_OUTPUT%%$'\t'*}"
  SCOPE_DETAIL="${SCOPE_OUTPUT#*$'\t'}"
  if [[ "$SCOPE_RC" -ne 0 ]]; then
    RC=3
  fi
fi

REMOTE_CMD_COUNT=""
REMOTE_AUDIT="${RUN_DIR}/remote_audit.log"
if [[ "$NETWORK_MODE" != "off" ]]; then
  if ! REMOTE_CMD_COUNT="$(python3 - "$LOG_FILE" "$REMOTE_AUDIT" "$REMOTE_NAME" "$REMOTE_AUDIT_CMDS_JSON" <<'PY'
import json, os, re, sys

log_path, audit_path, profile, audit_commands_json = sys.argv[1:]
extra_audit_cmds = json.loads(audit_commands_json)
tool_alts = ["ssh", "scp", "rsync", "sftp"] + [re.escape(c) for c in extra_audit_cmds]
remote_tool = re.compile(r"(?:^|[\s/;&|('`\"])(?:" + "|".join(tool_alts) + r")(?=$|[\s;&|)'`\"])")
commands = {}
command_lines = None
with open(log_path, encoding="utf-8", errors="replace") as log:
    for raw_line in log:
        line = raw_line.rstrip("\r\n")
        if command_lines is None:
            if line.strip() == "exec":
                command_lines = []
            continue
        if not line.startswith((" succeeded in", " exited ", " failed")):
            command_lines.append(line)
            continue
        command = "\n".join(command_lines).strip()
        command_lines = None
        command = re.sub(r"^/(?:bin|usr/bin)/(?:z|ba)?sh\s+-[a-z]+\s+", "", command)
        command = re.sub(r"\s+in\s+\S+$", "", command)
        if len(command) >= 2 and command[0] == command[-1] and command[0] in "'\"":
            command = command[1:-1]
        if remote_tool.search(command):
            commands[command] = None

if commands or profile:
    # RUN_DIR is writable by the sandboxed worker: create exclusively and never follow a planted symlink.
    fd = os.open(audit_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as audit:
        for command in commands:
            print(command, file=audit)
    print(len(commands))
PY
)"; then
    REMOTE_CMD_COUNT=""
    echo "Warning: could not summarize remote commands observed in the raw log." >&2
  fi
fi

echo "codex_exit_code=${RC}"
echo "codex_mode=${MODE}"
echo "codex_model=${MODEL} (effort=${EFFORT}, tier=${SERVICE_TIER:-inherit})"
echo "codex_duration_sec=${DURATION_SEC}"
echo "codex_tokens=${TOKENS_USED:-unknown}"
echo "codex_search=${SEARCH_MODE}"
if [[ "$SEARCH_MODE" == "disabled" ]]; then
  echo "codex_apps=off"
fi
echo "codex_network=${NETWORK_MODE}"
if [[ -n "$REMOTE_NAME" ]]; then
  echo "codex_remote=${REMOTE_NAME}"
fi
if [[ -n "$REMOTE_CMD_COUNT" ]]; then
  echo "codex_remote_cmds_observed=${REMOTE_CMD_COUNT}"
  echo "codex_remote_audit=${REMOTE_AUDIT}"
fi
if [[ "$RC" -eq 124 ]]; then
  echo "codex_timeout_sec=${TIMEOUT_SEC}"
fi
if [[ "$WORKTREE" -eq 1 ]]; then
  echo "codex_worktree=enabled"
  echo "codex_workdir=${CODEX_WORKDIR:-unknown}"
fi
if [[ -n "$SCOPE_STATUS" ]]; then
  echo "codex_scope_gate=${SCOPE_STATUS} (${SCOPE_DETAIL})"
fi

python3 - "$LIVE_META" "$RC" "$DURATION_SEC" "${TOKENS_USED:-unknown}" "$OUT_FILE" "${SCOPE_STATUS:-}" "${SESSION_ID:-}" <<'PY' >/dev/null 2>&1 || true
import json, os, sys
meta_path, rc_s, dur_s, tokens, out_file, scope_st, sid = sys.argv[1:8]
rc = int(rc_s)
data = {}
if os.path.isfile(meta_path):
    with open(meta_path, "r", encoding="utf-8") as f:
        data = json.load(f)
result_status = ""
summary = ""
if os.path.isfile(out_file) and os.path.getsize(out_file) > 0:
    try:
        with open(out_file, "r", encoding="utf-8") as f:
            res = json.load(f)
        result_status = str(res.get("status", ""))
        summary = str(res.get("summary", ""))
    except Exception:
        pass
if rc == 124:
    final_status = "timeout"
elif scope_st == "VIOLATION" or rc == 3:
    final_status = "violation"
elif rc != 0:
    final_status = "failed"
elif result_status:
    final_status = result_status
else:
    final_status = "done"
data.update({
    "status": final_status,
    "exit_code": rc,
    "duration_sec": int(dur_s),
    "tokens": tokens,
    "session_id": sid,
    "summary": summary[:180],
    "end_ts": int(data.get("start_ts", 0)) + int(dur_s),
})
tmp = meta_path + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False)
os.replace(tmp, meta_path)
PY
if [[ -n "$RESUME_ID" ]]; then
  echo "codex_session_mode=resumed"
elif [[ "$PERSIST" -eq 1 ]]; then
  echo "codex_session_mode=persisted"
else
  echo "codex_session_mode=ephemeral"
fi
echo "codex_session_id=${SESSION_ID}"
if [[ "$PERSIST" -eq 1 && -z "$RESUME_ID" && "$LABEL" != "-" ]]; then
  echo "codex_label=${LABEL}"
fi
echo "codex_log=${LOG_FILE}"
if [[ -n "$LABEL_LOG_LINK" ]]; then
  echo "codex_label_log=${LABEL_LOG_LINK}"
fi
echo "codex_result=${OUT_FILE}"
echo "--- RESULT ---"

if [[ -s "$OUT_FILE" ]]; then
  cat "$OUT_FILE"
  echo ""
else
  echo "(no structured result produced; tail of raw log follows)"
  tail -n 40 "$LOG_FILE"
fi

exit "$RC"
