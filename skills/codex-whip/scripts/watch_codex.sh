#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BUILTIN_VIBES="${SCRIPT_DIR}/../resources/vibes.zh.json"
USER_VIBES="${CODEX_WHIP_HOME:-$HOME/.codex-whip}/vibes.json"

exec python3 - "$BUILTIN_VIBES" "$USER_VIBES" "$@" <<'PY'
import glob
import json
import os
import random
import re
import shutil
import sys
import time

BUILTIN_VIBES_PATH = sys.argv[1]
USER_VIBES_PATH = sys.argv[2]
ARGS = sys.argv[3:]

LIVE_DIR = "/tmp/codex-whip-live"
REPORTS_DIR = os.path.join(LIVE_DIR, "reports")
IS_TTY = sys.stdout.isatty()
USE_COLOR = IS_TTY and ("--no-color" not in ARGS)
ONCE = "--once" in ARGS
STREAM_MODE = "--stream" in ARGS
BOARD_MODE = ("--board" in ARGS) or (not STREAM_MODE)
MAX_CARD_EVENTS = 5
LABEL_FILTER = ""

i = 0
while i < len(ARGS):
    a = ARGS[i]
    if a in ("-h", "--help"):
        print(
            "Usage: watch_codex.sh [OPTIONS]\n"
            "  --board               Per-task card board view (default; isolates concurrent runs)\n"
            "  --stream              Append-only scrolling event stream view\n"
            "  --label <substring>   Only show tasks whose label matches substring\n"
            "  --events <N>          Max recent events per card in board mode (default: 5)\n"
            "  --no-color            Disable ANSI colors\n"
            "  --once                Render one snapshot and exit (useful for scripts/tests)\n"
            f"\nCustom phrase corpus: {USER_VIBES_PATH}\n"
            f"Per-task archived timelines: {REPORTS_DIR}/"
        )
        sys.exit(0)
    elif a == "--label" and i + 1 < len(ARGS):
        LABEL_FILTER = ARGS[i + 1].strip().lower()
        i += 2
    elif a == "--events" and i + 1 < len(ARGS):
        try:
            MAX_CARD_EVENTS = max(1, int(ARGS[i + 1]))
        except ValueError:
            pass
        i += 2
    else:
        i += 1

def c(code, text):
    return f"\033[{code}m{text}\033[0m" if USE_COLOR else text

DEFAULT_VIBES = {
    "start": ["领命出征，正式开干！"],
    "cooking": ["正在认真处理中"],
    "done": ["已交卷，请主控核验 diff 与测试！"],
    "ask": ["举手请示：遇到待确认问题，等主控处理！"],
    "partial": ["先交阶段成果，仍有遗留项待续！"],
    "violation": ["警报！Scope Gate 拦下越界改动（exit=3）！"],
    "timeout": ["超时熔断（exit=124），请查日志定位！"],
    "failed": ["执行报错，请查日志定位根因！"],
}

def load_vibes():
    vibes = {k: list(v) for k, v in DEFAULT_VIBES.items()}
    for path in (BUILTIN_VIBES_PATH, USER_VIBES_PATH):
        if not path or not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                continue
            mode = str(raw.get("mode", "append")).lower()
            for key in DEFAULT_VIBES:
                items = raw.get(key)
                if isinstance(items, list):
                    clean = [str(x).strip() for x in items if str(x).strip()]
                    if not clean:
                        continue
                    if mode == "replace" or path == BUILTIN_VIBES_PATH:
                        vibes[key] = clean
                    else:
                        vibes[key] = list(dict.fromkeys(vibes[key] + clean))
        except Exception:
            continue
    return vibes

VIBES = load_vibes()
SPINNER = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]

def pick(key, seed_int=None):
    arr = VIBES.get(key) or DEFAULT_VIBES[key]
    if seed_int is not None:
        return arr[seed_int % len(arr)]
    return random.choice(arr)

def now_str():
    return time.strftime("%H:%M:%S")

def safe_slug(text):
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", str(text)).strip("-")
    return (s[:40] or "task")

def short_model(model, effort):
    return f"{str(model).replace('gpt-6.2-', '')}/{effort}"

def clean_cmd(cmd_line):
    s = cmd_line.strip()
    s = re.sub(r"^/(?:bin|usr/bin)/(?:z|ba)?sh\s+-[a-z]+\s+", "", s)
    s = re.sub(r"\s+in\s+\S+$", "", s)
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        s = s[1:-1]
    s = " ".join(s.split())
    return s[:92] + ("..." if len(s) > 92 else "")

def clip(text, max_len):
    return text if len(text) <= max_len else text[: max(1, max_len - 1)] + "…"

class RunTracker:
    def __init__(self, meta):
        self.run_id = meta["run_id"]
        self.meta = meta
        self.offset = 0
        self.announced_start = False
        self.announced_end = False
        self.expect_exec_cmd = False
        self.in_codex_text = False
        self.web_started = 0
        self.web_done = 0
        self.last_action = ""
        self.events = []  # list of (ts, icon_label, text, color_code)
        self.report_path = ""
        self.seed = sum(ord(ch) for ch in self.run_id)

    def label(self):
        return str(self.meta.get("label") or self.run_id)

    def tag(self):
        me = short_model(self.meta.get("model", "sol"), self.meta.get("effort", "high"))
        return c("36;1", f"[{self.label()} · {me}]")

    def add_event(self, icon_label, text, color_code="37"):
        ts = now_str()
        self.events.append((ts, icon_label, text, color_code))
        if STREAM_MODE:
            print(f"{c('90', ts)} {self.tag()} {c(color_code, icon_label)} {text}", flush=True)

    def poll_log(self):
        log_file = self.meta.get("log_file", "")
        if not log_file or not os.path.isfile(log_file):
            return
        try:
            with open(log_file, "r", encoding="utf-8", errors="replace") as f:
                f.seek(self.offset)
                chunk = f.read()
                self.offset = f.tell()
        except OSError:
            return
        if not chunk:
            return
        for raw_line in chunk.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line == "exec":
                self.expect_exec_cmd = True
                self.in_codex_text = False
                continue
            if self.expect_exec_cmd:
                self.expect_exec_cmd = False
                cmd = clean_cmd(line)
                if cmd:
                    self.last_action = f"执行 `{cmd[:34]}`"
                    self.add_event("⚙ 执行命令:", cmd, "33")
                continue
            if "web_run started" in line or ("web_search" in line and "started" in line):
                self.web_started += 1
                self.last_action = f"联网检索({self.web_started}次)"
                if self.web_started == 1 or self.web_started % 4 == 0:
                    self.add_event("🌐 联网检索:", f"已发起第 {self.web_started} 次搜索", "34")
                continue
            if "web_run (completed)" in line:
                self.web_done += 1
                if self.web_done % 4 == 0:
                    self.add_event("🔎 检索回收:", f"已完成 {self.web_done}/{self.web_started}", "34")
                continue
            if line == "codex":
                self.in_codex_text = True
                continue
            if line in ("user", "tokens used", "--------") or line.startswith(("workdir:", "model:", "provider:", "approval:", "sandbox:", "reasoning ", "session id:")):
                self.in_codex_text = False
                continue
            if self.in_codex_text:
                if line.startswith("{") or line.startswith('"') or line.startswith("}"):
                    self.in_codex_text = False
                    continue
                if len(line) >= 6:
                    snippet = line[:100] + ("..." if len(line) > 100 else "")
                    self.last_action = "整理阶段结论"
                    self.add_event("💬 阶段进展:", snippet, "35")
                    self.in_codex_text = False

    def export_report(self):
        if self.report_path:
            return
        os.makedirs(REPORTS_DIR, exist_ok=True)
        fname = f"{safe_slug(self.label())}-{self.run_id}.md"
        out_path = os.path.join(REPORTS_DIR, fname)

        res_obj = {}
        res_file = self.meta.get("result_file", "")
        if res_file and os.path.isfile(res_file):
            try:
                with open(res_file, "r", encoding="utf-8") as f:
                    res_obj = json.load(f)
            except Exception:
                res_obj = {}

        st = self.meta.get("status", "unknown")
        lines = [
            f"# Codex Task Timeline: `{self.label()}`",
            "",
            f"- **Run ID**: `{self.run_id}`",
            f"- **Session ID**: `{self.meta.get('session_id') or '-'}`",
            f"- **Model**: `{self.meta.get('model')}` (`effort={self.meta.get('effort')}`, `mode={self.meta.get('mode')}`)",
            f"- **Workdir**: `{self.meta.get('workdir', '')}`",
            f"- **Outcome**: `{st}` (exit=`{self.meta.get('exit_code', '')}`, duration=`{self.meta.get('duration_sec', 0)}s`, tokens=`{self.meta.get('tokens', 'unknown')}`)",
            f"- **Raw Log**: `{self.meta.get('log_file', '')}`",
            "",
            "## Timeline",
        ]
        if self.events:
            for ts, icon_label, text, _ in self.events:
                lines.append(f"- `{ts}` {icon_label} {text}")
        else:
            lines.append("- (no intermediate exec/search/status events captured)")

        lines.append("")
        lines.append("## Structured Receipt")
        summary = res_obj.get("summary") or self.meta.get("summary") or "(none)"
        lines.append(f"- **Summary**: {summary}")
        for field, title in (
            ("files_changed", "Files Changed"),
            ("checks", "Checks"),
            ("evidence_refs", "Evidence Refs"),
            ("risks_or_open_questions", "Risks / Open Questions"),
        ):
            items = res_obj.get(field) or []
            if items:
                lines.append(f"- **{title}**:")
                for it in items:
                    lines.append(f"  - {it}")
        try:
            with open(out_path, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            self.report_path = out_path
        except OSError:
            pass

    def maybe_announce_start(self):
        if self.announced_start:
            return
        self.announced_start = True
        if STREAM_MODE:
            mode = "只读审查" if self.meta.get("mode") == "review" else "实操执行"
            wd = os.path.basename(self.meta.get("workdir", "").rstrip("/")) or "."
            print(f"{c('90', now_str())} {self.tag()} {c('32;1', '🔥 ' + pick('start', self.seed))} [模式={mode} · 目录={wd}]", flush=True)

    def maybe_announce_end(self):
        if self.announced_end:
            return
        st = self.meta.get("status", "running")
        if st == "running":
            return
        self.announced_end = True
        self.export_report()
        if STREAM_MODE:
            dur = self.meta.get("duration_sec", 0)
            tok = self.meta.get("tokens", "unknown")
            rc = self.meta.get("exit_code", 0)
            summary = self.meta.get("summary", "")
            stats = f"status={st} · exit={rc} · {dur}s · {tok} tokens"
            badge_map = {
                "done": ("32;1", "👏 ", "done"),
                "ask": ("33;1", "🙋 ", "ask"),
                "partial": ("33;1", "🧩 ", "partial"),
                "violation": ("31;1", "🚨 ", "violation"),
                "timeout": ("31;1", "⏰ ", "timeout"),
            }
            col, ico, key = badge_map.get(st, ("31;1", "💥 ", "failed"))
            print(f"{c('90', now_str())} {self.tag()} {c(col, ico + pick(key, self.seed))} ({stats})", flush=True)
            if summary:
                print(f"           {c('90', '↳ 结论:')} {summary}", flush=True)
            if self.report_path:
                print(f"           {c('90', '↳ 归档简报:')} {self.report_path}", flush=True)

def render_board(trackers_dict, spin_i):
    cols = shutil.get_terminal_size((100, 30)).columns
    max_text = max(40, cols - 18)
    now_s = int(time.time())

    items = list(trackers_dict.values())
    running = [t for t in items if t.meta.get("status") == "running"]
    finished = [t for t in items if t.meta.get("status") != "running"]
    alerts = [t for t in finished if t.meta.get("status") in ("violation", "timeout", "failed", "ask")]

    running.sort(key=lambda t: int(t.meta.get("start_ts", 0)), reverse=True)
    finished.sort(key=lambda t: int(t.meta.get("end_ts", t.meta.get("start_ts", 0))), reverse=True)
    ordered = running + finished[:6]

    out = []
    header = (
        f"📡 codex-whip 并发调度大屏 | "
        f"运行中: {len(running)} · 已结束: {len(finished)} · 告警/待决: {len(alerts)} | "
        f"{now_str()} (Ctrl+C 退出)"
    )
    out.append(c("1;36", header))
    if LABEL_FILTER:
        out.append(c("90", f"   过滤条件: label 包含 '{LABEL_FILTER}'"))
    out.append(c("90", "─" * min(cols, 110)))

    if not ordered:
        out.append(c("90", "💤 后厨待命中，等待主控派活...（任意新任务启动后会自动在此生成独立卡片）"))
    else:
        for t in ordered:
            st = t.meta.get("status", "running")
            mode = "只读审查" if t.meta.get("mode") == "review" else "实操执行"
            wd = os.path.basename(t.meta.get("workdir", "").rstrip("/")) or "."
            me = short_model(t.meta.get("model", "sol"), t.meta.get("effort", "high"))

            if st == "running":
                elapsed = max(0, now_s - int(t.meta.get("start_ts", now_s)))
                phrase = pick("cooking", t.seed + (elapsed // 8))
                ch = SPINNER[spin_i % len(SPINNER)]
                right = c("32;1", f"{ch} {phrase} ({elapsed}s)")
                icon = "🔥"
            else:
                dur = t.meta.get("duration_sec", 0)
                tok = t.meta.get("tokens", "unknown")
                rc = t.meta.get("exit_code", 0)
                stat_str = f"status={st} · exit={rc} · {dur}s · {tok} tokens"
                if st == "done":
                    icon, right = "👏", c("32;1", f"{pick('done', t.seed)} ({stat_str})")
                elif st == "ask":
                    icon, right = "🙋", c("33;1", f"{pick('ask', t.seed)} ({stat_str})")
                elif st == "partial":
                    icon, right = "🧩", c("33;1", f"{pick('partial', t.seed)} ({stat_str})")
                elif st == "violation":
                    icon, right = "🚨", c("31;1", f"{pick('violation', t.seed)} ({stat_str})")
                elif st == "timeout":
                    icon, right = "⏰", c("31;1", f"{pick('timeout', t.seed)} ({stat_str})")
                else:
                    icon, right = "💥", c("31;1", f"{pick('failed', t.seed)} ({stat_str})")

            out.append(f"┌─ {icon} {c('36;1', f'[{t.label()} · {me}]')} {c('90', f'{mode} · 目录={wd}')} ── {right}")

            recent = t.events[-MAX_CARD_EVENTS:]
            if recent:
                for ts, icon_label, text, col in recent:
                    out.append(f"│  {c('90', ts)} {c(col, icon_label)} {clip(text, max_text)}")
            else:
                out.append(f"│  {c('90', '⏳ 等待首个执行动作输出...')}")

            if st != "running":
                summary = t.meta.get("summary", "")
                if summary:
                    out.append(f"│  {c('1', '↳ 结论:')} {clip(summary, max_text)}")
                foot = f"归档简报: {t.report_path}" if t.report_path else f"原始日志: {t.meta.get('log_file', '')}"
            else:
                log_hint = t.meta.get("label_log") or t.meta.get("log_file", "")
                act = f"最近动作: {t.last_action} · " if t.last_action else ""
                foot = f"{act}日志: {log_hint}"
            out.append(c("90", f"└─ {clip(foot, max_text + 10)}"))
            out.append("")

    frame = "\n".join(out)
    if IS_TTY and not ONCE:
        sys.stdout.write("\033[H\033[J" + frame + "\n")
    else:
        sys.stdout.write(frame + "\n")
    sys.stdout.flush()

os.makedirs(LIVE_DIR, exist_ok=True)
start_watch_ts = time.time()
trackers = {}

if STREAM_MODE:
    print(c("1;36", f"📡 codex-whip 瀑布流日志模式 — 已载入 {len(VIBES['cooking'])} 条动态短语（Ctrl+C 退出）"), flush=True)

spin_i = 0
try:
    while True:
        for path in sorted(glob.glob(os.path.join(LIVE_DIR, "*.json"))):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    meta = json.load(f)
            except Exception:
                continue
            run_id = meta.get("run_id")
            if not run_id:
                continue
            label = str(meta.get("label", ""))
            if LABEL_FILTER and LABEL_FILTER not in label.lower():
                continue
            if run_id not in trackers:
                is_running = meta.get("status") == "running"
                end_ts = meta.get("end_ts", meta.get("start_ts", 0))
                if not is_running and (start_watch_ts - end_ts) > 300:
                    continue
                trackers[run_id] = RunTracker(meta)
                trackers[run_id].maybe_announce_start()
            else:
                trackers[run_id].meta = meta

            t = trackers[run_id]
            t.poll_log()
            t.maybe_announce_end()

        if BOARD_MODE:
            render_board(trackers, spin_i)
            spin_i += 1

        if ONCE:
            break
        time.sleep(0.5)
except KeyboardInterrupt:
    print(c("90", "\n👋 调度大屏已收工。"))
PY
