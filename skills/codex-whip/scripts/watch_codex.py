#!/usr/bin/env python3
"""Terminal monitor for codex-whip's plain-text run logs."""

import argparse
from collections import deque
import errno
import fcntl
from itertools import islice
import json
from math import gcd, prod
import os
import re
import select
import shlex
import signal
import stat
from string import Formatter
import subprocess
import sys
import tempfile
import termios
import time
import tty
import unicodedata


LIVE_DIR = os.environ.get("CODEX_WHIP_LIVE_DIR") or "/tmp/codex-whip-live"
MAX_CARD_EVENTS = 5
STAGE_EVENT = "💬 阶段进展:"
COMMAND_EVENT = "⚙ 执行命令:"
OUTCOMES = {
    "done": ("32;1", "👏", "done"),
    "ask": ("33;1", "🙋", "ask"),
    "partial": ("33;1", "🧩", "partial"),
    "violation": ("31;1", "🚨", "violation"),
    "timeout": ("31;1", "⏰", "timeout"),
    "disconnected": ("33;1", "⚠️", "disconnected"),
}
FAILED = ("31;1", "💥", "failed")
RETRYABLE_READ_ERRORS = {errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR}
LEGACY_LOG_PATH = r"/tmp/(codex-whip\.[a-zA-Z0-9]{6})/raw\.log"
LEGACY_SUPERVISOR = re.compile(r"^(?:\S*/)?python3(?:\.\d+)?\s+-\s+.+?\s"
                               + LEGACY_LOG_PATH + r"(?=\s+\d+(?:\s|$))")


def is_pid_alive(pid):
    if type(pid) is not int or pid <= 0:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OverflowError):
        pass
    return True


def active_legacy_runs():
    # The current runner records the PID of its short-lived metadata writer.
    # The worker supervisor's arguments identify the run by its unique log path.
    try:
        processes = subprocess.run(["ps", "-axww", "-o", "command="], capture_output=True,
                                   encoding="utf-8", errors="replace", timeout=1, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    return {match[1] for line in processes.stdout.splitlines()
            if (match := LEGACY_SUPERVISOR.match(line.lstrip()))}


def open_regular_readonly(path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a regular file")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def read_json_object(path, *, retry_transient=False):
    if isinstance(path, (str, os.PathLike)) and path:
        try:
            with open_regular_readonly(path) as source:
                data = json.load(source)
            if isinstance(data, dict):
                return data
        except OSError as error:
            if retry_transient and error.errno in RETRYABLE_READ_ERRORS:
                raise
        except (ValueError, RecursionError):
            pass
    return {}


def resolve_dead_run(meta, start):
    receipt = read_json_object(meta.get("result_file"))
    status = receipt.get("status")
    effective = dict(meta)
    paths = [meta.get("log_file")]
    if isinstance(status, str) and status.strip() and status.strip() != "running":
        effective.update(status=status, summary=str(receipt.get("summary", ""))[:180])
        paths.insert(0, meta.get("result_file"))
    else:
        effective["status"] = "disconnected"

    end = start
    for path in paths:
        if isinstance(path, (str, os.PathLike)) and path:
            try:
                with open_regular_readonly(path) as source:
                    end = int(os.fstat(source.fileno()).st_mtime)
                break
            except (OSError, ValueError):
                continue
    effective.update(end_ts=end, duration_sec=max(0, end - start))
    return effective


def color(code, text, enabled):
    return f"\033[{code}m{text}\033[0m" if enabled else text


DEFAULT_VIBES = {
    "start": ["领命出征，正式开干！"],
    "cooking": ["正在认真处理中"],
    "done": ["已交卷，请主控核验 diff 与测试！"],
    "ask": ["举手请示：遇到待确认问题，等主控处理！"],
    "partial": ["先交阶段成果，仍有遗留项待续！"],
    "violation": ["警报！Scope Gate 拦下越界改动（exit=3）！"],
    "timeout": ["超时熔断（exit=124），请查日志定位！"],
    "failed": ["执行报错，请查日志定位根因！"],
    "disconnected": ["进程已断开，未收到终态回执！"],
}

ACTIVITY_LABELS = {
    "read": "读取文件", "edit": "编辑代码", "test": "运行测试", "debug": "排查报错",
    "remote": "查看远端任务", "web": "检索资料", "think": "梳理思路",
}
DEFAULT_ACTIVITY_PARTS = {
    "read": {"default_target": "源码", "prefixes": ["拿着放大镜", "开着小台灯"],
             "verbs": ["翻看{target}", "细读{target}"], "suffixes": ["找线索", "捋上下文"]},
    "edit": {"default_target": "代码", "prefixes": ["撸起袖子", "稳住手腕"],
             "verbs": ["调整{target}", "给{target}打补丁"], "suffixes": ["补细节", "理顺逻辑"]},
    "test": {"default_target": "单测", "prefixes": ["摆好秒表", "坐稳小板凳"],
             "verbs": ["跑一遍{target}", "核验{target}"], "suffixes": ["验成色", "看结果"]},
    "debug": {"default_target": "报错", "prefixes": ["顺藤摸瓜", "拿着放大镜"],
              "verbs": ["追查{target}", "排查{target}"], "suffixes": ["找根因", "理线索"]},
    "remote": {"default_target": "远端任务", "prefixes": ["守着仪表盘", "盯稳指示灯"],
               "verbs": ["查看{target}", "跟进{target}"], "suffixes": ["看动静", "核状态"]},
    "web": {"default_target": "外部资料", "prefixes": ["带着小本本", "沿着线索"],
            "verbs": ["跟进{target}检索", "查看{target}的检索线索"], "suffixes": ["找出处", "补背景"]},
    "think": {"default_target": "思路", "prefixes": ["泡着枸杞", "摊开草稿纸"],
              "verbs": ["梳理{target}", "推演{target}"], "suffixes": ["找方向", "想下一步"]},
}


def valid_verb(template):
    try:
        fields = [(name, spec, conversion) for _, name, spec, conversion in Formatter().parse(template)
                  if name is not None]
    except ValueError:
        return False
    return bool(fields) and all(field == ("target", "", None) for field in fields)


def load_vibes(builtin_path, user_path):
    vibes = {key: list(phrases) for key, phrases in DEFAULT_VIBES.items()}
    activity_parts = {key: dict(parts) for key, parts in DEFAULT_ACTIVITY_PARTS.items()}
    appended_cooking = []
    for builtin, path in ((True, builtin_path), (False, user_path)):
        raw = read_json_object(path)
        replace = builtin or str(raw.get("mode", "")).lower() == "replace"
        for key in vibes:
            items = raw.get(key)
            if isinstance(items, list):
                clean = [str(item).strip() for item in items if str(item).strip()]
                if clean:
                    if not builtin and not replace and key == "cooking":
                        defaults = set(vibes[key]) | set(DEFAULT_VIBES[key])
                        appended_cooking = [item for item in dict.fromkeys(clean) if item not in defaults]
                    vibes[key] = clean if replace else list(dict.fromkeys(vibes[key] + clean))
                    if not builtin and replace and key == "cooking" and "activity_parts" not in raw:
                        activity_parts = None
        overrides = raw.get("activity_parts")
        if isinstance(overrides, dict):
            for key, parts in activity_parts.items():
                update = overrides.get(key)
                if not isinstance(update, dict):
                    continue
                target = update.get("default_target")
                if isinstance(target, str) and target.strip():
                    parts["default_target"] = target.strip()
                for field in ("prefixes", "verbs", "suffixes"):
                    values = update.get(field)
                    if not isinstance(values, list):
                        continue
                    clean = [value.strip() for value in values if isinstance(value, str) and value.strip()]
                    if field == "verbs":
                        clean = [value for value in clean if valid_verb(value)]
                    if clean:
                        parts[field] = list(dict.fromkeys(clean if replace else parts[field] + clean))
    vibes["activity_parts"] = activity_parts
    vibes["appended_cooking"] = appended_cooking
    return vibes


SPINNER = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]

def pick(vibes, key, seed):
    phrases = vibes[key]
    return phrases[seed % len(phrases)]

def now_str():
    return time.strftime("%H:%M:%S")

def safe_slug(text):
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", str(text)).strip("-")
    return (s[:40] or "task")

def short_model(model, effort):
    short = re.sub(r"^gpt-\d+(?:\.\d+)?-", "", str(model))
    return f"{short}/{effort}"

def clean_cmd(cmd_line):
    s = cmd_line.strip()
    s = re.sub(r"^/(?:bin|usr/bin)/(?:z|ba)?sh\s+-[a-z]+\s+", "", s)
    s = re.sub(r"\s+in\s+\S+$", "", s)
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        s = s[1:-1]
    s = " ".join(s.split())
    return s


STEP_MARKERS = {
    "✓": "✓", "✔": "✓", "[x]": "✓", "[X]": "✓",
    "◐": "◐", "[-]": "◐", "[~]": "◐", "[>]": "◐", "▶": "◐", "→": "◐",
    "○": "○", "[ ]": "○",
}
STEP_ITEM = re.compile(r"^(?:-\s+)?(\[[xX~> -]\]|[✓✔◐▶→○])\s*(.+)$")
TODO_LINE = re.compile(r"^\[TODO\](?:\s+(.*))?$")
CODE_FENCE = re.compile(r"^(`{3,})([^`]*)$")
HEADER_KEYS = ("workdir:", "model:", "provider:", "approval:", "sandbox:", "reasoning ", "session id:")
SECTION_PREFIXES = HEADER_KEYS + ("{", "patch:", "diff --git ")
SECTION_MARKERS = {"exec", "codex", "user", "tokens used", "--------", "apply patch", "file update",
                   "file update:", "thinking"}
PATCH_MARKERS = {"apply patch", "file update", "file update:"}
PATCH_FILE = re.compile(r"^(?:\*\*\* (?:Add|Update|Delete) File:\s*|[AMDR]\s+)(.+)$")
COMMAND_FAILED = re.compile(r"^(?:exited\s+[1-9]\d*|failed\b)")
WEB_EVENT = re.compile(r"^(?:tool\s+)?web_(?:run|search)\b")
COMMAND_ACTIVITIES = tuple((activity, re.compile(r"\b(?:" + pattern + r")\b", re.IGNORECASE)) for activity, pattern in (
    ("remote", r"ssh|scp|rsync|sftp|nvidia-smi|squeue|sbatch|scancel|train|eval|infer|monitor|queue|wandb|tensorboard"),
    ("test", r"pytest|unittest|npm\s+test|pnpm\s+test|yarn\s+test|cargo\s+test|go\s+test|bash\s+-n|"
             r"py_compile|mypy|ruff|flake8|eslint|tsc|git\s+diff\s+--check"),
    ("edit", r"sed\s+-i|git\s+apply|patch|tee|mv|cp|chmod|mkdir|touch"),
    ("read", r"rg|grep|sed|cat|head|tail|find|ls|wc|stat|file|readlink|git\s+(?:status|diff|log|show)"),
))
CODE_FILENAME = re.compile(r"\.(?:py|sh|js|ts|json|md|yaml|yml|toml|sql|rs|go|c|h|cpp|txt)$", re.IGNORECASE)


def short_target(path):
    path = path.strip().strip("\"'")
    if path.startswith("-") or any(char in path for char in ":=@?#"):
        return ""
    name = os.path.basename(path)
    return name[:24] if re.fullmatch(r"[\w. -]+", name) and name not in (".", "..") else ""


def command_target(command):
    try:
        parts = shlex.split(command)
    except ValueError:
        return ""
    for part in parts:
        if CODE_FILENAME.search(part) and (target := short_target(part)):
            return target
    return ""


def parse_step(text):
    match = STEP_ITEM.fullmatch(text.strip())
    if match:
        marker, label = match.groups()
        return STEP_MARKERS[marker], label


class RunTracker:
    def __init__(self, meta, max_events=MAX_CARD_EVENTS, on_event=None, *, observed_times=None):
        self.run_id = meta["run_id"]
        self.meta = meta
        self.meta_path = None
        self.inferred_end = False
        self.offset = 0
        self.byte_buf = b""
        self.expect_exec_cmd = False
        self.in_codex_text = False
        self.fence_size = 0
        self.paragraph_noted = False
        self.pending_steps = None
        self.steps = []
        self.stage_notes = deque(maxlen=3)
        self.events = deque(maxlen=max(200, max_events))
        self.event_times = []
        self.replay_times = iter(observed_times) if observed_times is not None else None
        self.on_event = on_event
        self.web_started = 0
        self.web_done = 0
        self.cmd_count = 0
        self.activity = "think"
        self.activity_target = ""
        self.activity_seq = 0
        self.last_log_mtime = 0.0
        self.expect_patch_path = False
        self.last_action = ""
        self.announced_end = False
        self.report_path = ""
        self.seed = sum(ord(ch) for ch in self.run_id)

    def label(self):
        return str(self.meta.get("label") or self.run_id)

    def model_label(self):
        return short_model(self.meta.get("model", "sol"), self.meta.get("effort", "high"))

    def tag(self):
        return f"[{self.label()} · {self.model_label()}]"

    def directory(self):
        return os.path.basename(str(self.meta.get("workdir") or "").rstrip("/")) or "."

    def mode_dir(self):
        mode = "只读审查" if self.meta.get("mode") == "review" else "实操执行"
        return f"{mode} · 目录={self.directory()}"

    def add_event(self, icon_label, message, code):
        if self.replay_times is None:
            timestamp = now_str()
            self.event_times.append(timestamp)
        else:
            timestamp = next(self.replay_times, None) or now_str()
        event = (timestamp, icon_label, message, code)
        self.events.append(event)
        if self.on_event:
            self.on_event(event)

    def commit_steps(self):
        if self.pending_steps:
            self.steps = self.pending_steps
        self.pending_steps = None

    def set_activity(self, activity, target=""):
        if (activity, target) != (self.activity, self.activity_target):
            self.activity, self.activity_target = activity, target
            self.activity_seq += 1

    def parse_line(self, raw_line):
        line = raw_line.decode("utf-8", errors="replace").strip()

        fence = CODE_FENCE.fullmatch(line) if self.in_codex_text else None
        if self.fence_size:
            if fence and len(fence[1]) >= self.fence_size and not fence[2]:
                self.fence_size = 0
            return
        if line in SECTION_MARKERS or line.startswith(SECTION_PREFIXES):
            self.commit_steps()
            self.expect_exec_cmd = line == "exec"
            self.in_codex_text = line == "codex"
            self.fence_size = 0
            self.paragraph_noted = False
            self.expect_patch_path = line.startswith("patch: completed") or line in {"file update", "file update:"}
            if line in PATCH_MARKERS or line.startswith("patch:"):
                self.set_activity("edit", self.activity_target if self.activity == "edit" else "")
            elif self.activity == "edit" and line.startswith("diff --git "):
                dest = re.search(r'(?:\s+b/(.+)|\s+"b/(.+)")$', line)
                if dest and (target := short_target(dest[1] or dest[2])):
                    self.set_activity("edit", target)
            elif line in {"codex", "thinking"}:
                self.set_activity("think")
            return

        if self.in_codex_text:
            if self.pending_steps is not None:
                step = parse_step(line)
                if step:
                    self.pending_steps.append(step)
                    return
                self.commit_steps()
            if fence:
                self.fence_size = len(fence[1])
                self.paragraph_noted = False
                return

        if not line:
            self.paragraph_noted = False
            return
        if self.expect_exec_cmd:
            self.expect_exec_cmd = False
            command = clean_cmd(line)
            if command:
                self.cmd_count += 1
                self.last_action = f"执行 `{command[:34]}`"
                activity = next((name for name, pattern in COMMAND_ACTIVITIES if pattern.search(command)), "think")
                target = command_target(command) if activity in {"read", "edit", "test"} else ""
                self.set_activity(activity, target)
                self.add_event(COMMAND_EVENT, command, "33")
            return
        if self.activity == "edit":
            patch_file = PATCH_FILE.match(line)
            path = patch_file[1] if patch_file else ""
            if self.expect_patch_path and not path and ("/" in line or CODE_FILENAME.search(line) or len(line.split()) == 1):
                path = line
            if path and (target := short_target(path)):
                self.set_activity("edit", target)
                self.expect_patch_path = False
                return
        if not self.in_codex_text and COMMAND_FAILED.match(line):
            self.set_activity("debug", self.activity_target)
            return
        # The merged plain-text log makes Todo markers a display heuristic.
        todo = TODO_LINE.fullmatch(line) if self.in_codex_text else None
        if todo:
            if todo[1] is None:
                self.pending_steps = []
            else:
                steps = [parse_step(item) for item in re.split(r"[|｜]", todo[1])]
                steps = [step for step in steps if step]
                if steps:
                    self.steps = steps
        elif WEB_EVENT.search(line):
            if "started" in line or self.web_started == 0:
                self.web_started += 1
                self.last_action = f"联网检索({self.web_started}次)"
                if self.web_started == 1 or self.web_started % 4 == 0:
                    self.add_event("🌐 联网检索:", f"已发起第 {self.web_started} 次搜索", "34")
            self.set_activity("web", f"第{self.web_started}次")
            if "completed" in line:
                self.web_done += 1
                if self.web_done % 4 == 0:
                    self.add_event("🔎 检索回收:", f"已完成 {self.web_done}/{self.web_started}", "34")
        elif self.in_codex_text and not self.paragraph_noted:
            self.paragraph_noted = True
            self.stage_notes.append(line)
            self.last_action = "整理阶段结论"
            self.add_event(STAGE_EVENT, line, "35")

    def poll_log(self, finished=False):
        path = self.meta.get("log_file")
        if not isinstance(path, (str, os.PathLike)) or not path:
            return False
        try:
            with open_regular_readonly(path) as source:
                self.last_log_mtime = os.fstat(source.fileno()).st_mtime
                source.seek(self.offset)
                while True:
                    chunk = source.read(65536)
                    if not chunk:
                        break
                    self.offset += len(chunk)
                    *lines, self.byte_buf = (self.byte_buf + chunk).split(b"\n")
                    for line in lines:
                        self.parse_line(line)
        except (OSError, ValueError):
            return False
        if finished:
            if self.byte_buf:
                self.parse_line(self.byte_buf)
                self.byte_buf = b""
            self.commit_steps()
        return True

    def write_report(self, output):
        meta = self.meta
        try:
            receipt = read_json_object(meta.get("result_file"), retry_transient=True)
        except OSError:
            return False
        lines = [
            f"# Codex Task Timeline: `{self.label()}`",
            "",
            f"- **Run ID**: `{self.run_id}`",
            f"- **Session ID**: `{meta.get('session_id') or '-'}`",
            f"- **Model**: `{meta.get('model')}` (`effort={meta.get('effort')}`, `mode={meta.get('mode')}`)",
            f"- **Workdir**: `{meta.get('workdir', '')}`",
            f"- **Outcome**: `{meta.get('status', 'unknown')}` (exit=`{meta.get('exit_code', '')}`, duration=`{meta.get('duration_sec', 0)}s`, tokens=`{meta.get('tokens', 'unknown')}`)",
            f"- **Raw Log**: `{meta.get('log_file', '')}`",
            "",
            "## Timeline",
        ]
        output.write("\n".join(lines) + "\n")

        def write_event(event):
            ts, icon_label, message, _ = event
            output.write(f"- `{ts}` {icon_label} {message}\n")

        archive = RunTracker(meta, on_event=write_event, observed_times=self.event_times)
        if not archive.poll_log(finished=True):
            return False
        if not archive.events:
            output.write("- (no intermediate exec/search/status events captured)\n")
        summary = receipt.get("summary") or meta.get("summary") or "(none)"
        output.write(f"\n## Structured Receipt\n- **Summary**: {summary}\n")
        for field, title in (
            ("files_changed", "Files Changed"),
            ("checks", "Checks"),
            ("evidence_refs", "Evidence Refs"),
            ("risks_or_open_questions", "Risks / Open Questions"),
        ):
            items = receipt.get(field)
            if isinstance(items, list) and items:
                output.write(f"- **{title}**:\n")
                for item in items:
                    output.write(f"  - {item}\n")
        return True

    def export_report(self, reports_dir):
        if self.inferred_end or self.report_path:
            return
        fname = f"{safe_slug(self.label())}-{self.run_id}.md"
        out_path = os.path.join(reports_dir, fname)
        try:
            os.makedirs(reports_dir, exist_ok=True)
            # mkstemp uses O_CREAT | O_EXCL and O_NOFOLLOW where available.
            fd, temp_path = tempfile.mkstemp(prefix=f"{fname}.{os.getpid()}.", suffix=".tmp", dir=reports_dir)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as output:
                    if not self.write_report(output):
                        return
                try:
                    os.link(temp_path, out_path)
                except FileExistsError:
                    with open_regular_readonly(out_path) as winner:
                        original = os.fstat(winner.fileno())
                        if not original.st_size:
                            # Concurrent recoveries can open the same empty inode before it is replaced.
                            fcntl.flock(winner.fileno(), fcntl.LOCK_EX)
                            current = os.stat(out_path, follow_symlinks=False)
                            if not stat.S_ISREG(current.st_mode):
                                return
                            if not current.st_size:
                                if not os.path.samestat(original, current):
                                    return
                                os.replace(temp_path, out_path)
                                temp_path = None
                self.report_path = out_path
            finally:
                if temp_path is not None:
                    os.unlink(temp_path)
        except OSError:
            pass


def char_width(char):
    if unicodedata.category(char) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def width_index(text, max_cols):
    width = 0
    for index, char in enumerate(text):
        width += char_width(char)
        if width > max_cols:
            return index
    return len(text)


def wrap_width(text, first_prefix, cont_prefix, max_cols, max_lines=3):
    """Wrap plain text by display columns before adding ANSI styling."""
    text = "".join(" " if unicodedata.category(ch) in ("Cc", "Zl", "Zp") else ch for ch in text)
    if max_cols is None:
        return [first_prefix + text]
    if max_cols <= 0:
        return []
    text = text.rstrip()

    lines = []
    for _ in range(max_lines):
        prefix = cont_prefix if lines else first_prefix
        available = max_cols - sum(map(char_width, prefix))
        if available < 2:
            prefix, available = "", max_cols
        end = width_index(text, available)
        if end == len(text):
            lines.append(prefix + text)
            break
        if len(lines) + 1 == max_lines:
            end = width_index(text, available - 1)
            lines.append(prefix + text[:end].rstrip() + "…")
            break
        if end == 0:
            # A double-width glyph cannot fit in a one-column terminal.
            lines.append(prefix + "?")
            text = text[1:].lstrip()
            continue
        for index in range(end, 0, -1):
            left, right = text[index - 1], text[index]
            if right.isspace() or left.isspace() or (
                char_width(right) and (char_width(left) == 2 or char_width(right) == 2)
            ):
                end = index
                break
        lines.append(prefix + text[:end].rstrip())
        text = text[end:].lstrip()
        if not text:
            break
    return lines


def format_duration(sec):
    try:
        minutes, seconds = divmod(max(0, int(sec)), 60)
    except (TypeError, ValueError, OverflowError):
        return "?"
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h{minutes:02d}m" if minutes else f"{hours}h"
    if minutes:
        return f"{minutes}m{seconds:02d}s" if seconds else f"{minutes}m"
    return f"{seconds}s"


def compose_running_phrase(tracker, vibes, now):
    quiet = now - tracker.last_log_mtime
    if tracker.last_log_mtime > 0 and quiet >= 120:
        return f"静默等待输出（{ACTIVITY_LABELS[tracker.activity]} · 已 {format_duration(quiet)} 无新日志）"
    elapsed = max(0, int(now) - tracker.meta.get("start_ts", int(now)))
    slot = elapsed // 20
    fallback = None if vibes["cooking"] != DEFAULT_VIBES["cooking"] else DEFAULT_ACTIVITY_PARTS
    parts = vibes.get("activity_parts", fallback)
    if parts is None:
        return pick(vibes, "cooking", tracker.seed + tracker.activity_seq + slot)
    appended = vibes.get("appended_cooking")
    if appended:
        cycle, phase = divmod(slot, 4)
        if phase == 3:
            return appended[(cycle + tracker.seed + tracker.activity_seq) % len(appended)]
        slot -= cycle

    bucket = parts[tracker.activity]
    lists = [bucket[key] for key in ("prefixes", "verbs", "suffixes")]
    size = prod(map(len, lists))
    step = 17
    while gcd(step, size) != 1:
        step += 1
    # Mixed-radix digits visit the whole product even when lists share lengths.
    index = (slot * step) % size
    phrase = []
    for choices, stride in zip(lists, (7, 11, 13)):
        index, digit = divmod(index, len(choices))
        offset = tracker.seed * stride + tracker.activity_seq * (stride + 2)
        phrase.append(choices[(digit + offset) % len(choices)])
    prefix, verb, suffix = phrase
    action = verb.format(target=tracker.activity_target or bucket["default_target"])
    if action.endswith("中") and suffix.startswith("中"):
        suffix = suffix[1:]
    return " ".join((prefix + action + suffix).split())


def stats(meta):
    status = meta.get("status", "running")
    rc = meta.get("exit_code", "?")
    duration = format_duration(meta.get("duration_sec", 0))
    tokens = meta.get("tokens", "unknown")
    return f"status={status} · exit={rc} · {duration} · {tokens} tokens"


def render_card(tracker, vibes, spin, expanded, slot, max_rows, max_events, interactive, cols, use_color,
                selected=False):
    meta = tracker.meta
    status = meta.get("status", "running")
    if status == "running":
        now = time.time()
        elapsed = max(0, int(now) - meta.get("start_ts", int(now)))
        phrase = compose_running_phrase(tracker, vibes, now)
        phrase = f"{SPINNER[spin % len(SPINNER)]} {phrase}"
        code, icon, timing = "32;1", "🔥", format_duration(elapsed)
    else:
        code, icon, key = OUTCOMES.get(status, FAILED)
        phrase = pick(vibes, key, tracker.seed)
        timing = stats(meta)

    def block(text, shade, prefix="│  ", marker=None):
        first = f"{prefix}{marker} " if marker else prefix
        lines = wrap_width(text, first, "│    ", cols)
        styled = [color(shade, line, use_color) for line in lines]
        if use_color and marker == "✓" and lines and lines[0].startswith(first):
            styled[0] = prefix + color("32", marker, True) + " " + color(shade, lines[0][len(first):], True)
        return styled

    def step(marker, label):
        shade = {"✓": "90", "◐": "36;1", "○": "90", "?": code}[marker]
        return block(label, shade, marker=marker)

    number = f"[{slot}] " if slot else ""
    prefix = f"┌─ {number}{'▶ ' if selected else ''}"
    progress = ""
    if tracker.steps:
        done = sum(marker == "✓" for marker, _ in tracker.steps)
        progress = f"{done}/{len(tracker.steps)} 步 · "
    identity = f"{icon} {tracker.label()} · {tracker.model_label()}"
    metadata = f"{progress}{timing}"
    spacing = (cols or 0) - sum(map(char_width, prefix + identity + metadata))
    gap = " " * spacing if spacing >= 2 else " · "
    header = block(identity + gap + metadata, "1;96" if selected else code, prefix)
    directory = f"目录={tracker.directory()}"
    if meta.get("mode") == "review":
        directory = f"只读审查 · {directory}"
    header += block(f"{phrase} · {directory}", code)

    paths = [("日志", meta.get("log_file") or "-")]
    if tracker.report_path:
        paths.append(("归档", tracker.report_path))
    summary = block(f"↳ 结论: {meta['summary']}", "1") if status != "running" and meta.get("summary") else []
    count = f"{tracker.cmd_count} 条命令"
    if slot:
        toggle = "▾" if expanded else "▸"
        action = "收起" if expanded else "展开"
        detail = f"{toggle} 按 [{slot}] {action}详情 ({count})"
    else:
        detail = f"详情: {count}"
        if expanded and tracker.last_action:
            detail += f" · 最近: {tracker.last_action}"
        if not interactive:
            detail += " · " + " · ".join(f"{label}: {path}" for label, path in paths)
    footer = block(detail, "90", "└─ ")

    body = []
    newest_first = expanded or not tracker.steps
    if expanded:
        recent = list(islice(reversed(tracker.events), max_events))
        body = [block(f"{ts} {label} {message}", shade) for ts, label, message, shade in reversed(recent)]
    elif tracker.steps:
        body = [step(marker, label) for marker, label in tracker.steps]
    elif tracker.stage_notes:
        notes = list(tracker.stage_notes)
        latest = "◐" if status == "running" else "✓" if status == "done" else "?"
        body = [step(latest if index == len(notes) - 1 else "✓", note) for index, note in enumerate(notes)]
    if not body:
        activity = f"已执行 {count}" if tracker.cmd_count else "等待首个执行动作输出"
        body.append(block(f"⏳ {activity}", "90"))

    room = None
    if max_rows is not None:
        if len(header) >= max_rows:
            return header[:max_rows]
        room = max_rows - len(header)
        if len(footer) <= room:
            room -= len(footer)
        else:
            footer = []
        if len(summary) <= room:
            room -= len(summary)
        else:
            summary = []
        chosen = []
        for lines in reversed(body) if newest_first else body:
            if len(lines) > room:
                if not chosen and room:
                    chosen.append(lines[:room])
                    room = 0
                break
            chosen.append(lines)
            room -= len(lines)
        body = list(reversed(chosen)) if newest_first else chosen
    path_rows = []
    if expanded and interactive:
        for label, path in paths:
            lines = block(f"{label}: {path}", "90")
            if room is not None and len(lines) > room:
                break
            path_rows.extend(lines)
            if room is not None:
                room -= len(lines)
    return header + [line for lines in body for line in lines] + summary + path_rows + footer


class BoardViewport:
    def __init__(self):
        self.selected_id = None
        self.scroll_top = 0
        self.ordered_ids = []
        self.follow_top = True

    def move(self, delta):
        if self.ordered_ids:
            index = self.ordered_ids.index(self.selected_id)
            index = max(0, min(len(self.ordered_ids) - 1, index + delta))
            self.selected_id = self.ordered_ids[index]


def is_empty_bounce(tracker):
    meta = tracker.meta
    if "duration_sec" not in meta:
        return False
    duration = meta["duration_sec"]
    tokens = meta.get("tokens")
    return (meta.get("status") == "failed"
            and type(duration) is int and 0 <= duration <= 2
            and tokens in (None, "", "unknown")
            and tracker.cmd_count == 0 and not tracker.steps and not tracker.stage_notes
            and not meta.get("summary"))


def render_board(trackers, vibes, spin, args, expanded_ids, hide_finished, interactive, size, viewport=None,
                 *, hide_empty_fails=True):
    cols, rows = size if size else (None, None)
    running = [t for t in trackers.values() if t.meta.get("status") == "running"]
    finished = [t for t in trackers.values() if t.meta.get("status") != "running"]
    hidden_bounces = 0
    if hide_empty_fails:
        visible_finished = [t for t in finished if not is_empty_bounce(t)]
        hidden_bounces = len(finished) - len(visible_finished)
        finished = visible_finished
    running.sort(key=lambda t: t.meta.get("start_ts", 0), reverse=True)
    finished.sort(key=lambda t: t.meta.get("end_ts", t.meta.get("start_ts", 0)), reverse=True)
    alerts = sum(t.meta.get("status") in ("violation", "timeout", "failed", "ask", "disconnected") for t in finished)
    header = (
        f"📡 codex-whip · 运行中: {len(running)} · 已结束: {len(finished)}"
        f" · 告警/待决: {alerts} · {now_str()}"
    )

    def block(text, shade):
        return [color(shade, line, args.use_color) for line in wrap_width(text, "", "   ", cols)]

    lines = block(header, "1;36")
    if args.label:
        lines.extend(block(f"过滤条件: label 包含 '{args.label}'", "90"))
    empty_fails_control = f"[e] 空错({hidden_bounces})" if hidden_bounces else "[e] 空错"
    if interactive:
        lines.extend(block(f"↑/↓ 移动 · [t] 回顶 · [a] 详情 · [c] 已结束 · {empty_fails_control} · [q] 退出", "90"))
    elif hidden_bounces:
        lines.extend(block(f"已隐藏空错({hidden_bounces}) · --show-empty-fails", "90"))
    lines.append(color("90", "─" * (cols or 110), args.use_color))
    ordered = running + ([] if hide_finished else finished)
    if viewport is None:
        viewport = BoardViewport()
    viewport.ordered_ids = [tracker.run_id for tracker in ordered]
    if viewport.follow_top or viewport.selected_id not in viewport.ordered_ids:
        viewport.selected_id = ordered[0].run_id if ordered else None
        viewport.scroll_top = 0
        viewport.follow_top = True
    if not ordered:
        message = "当前仅显示运行中任务。" if hide_finished and finished else "💤 后厨待命中，等待主控派活..."
        lines.extend(block(message, "90"))
        return "\n".join(lines[:rows]), []

    def indicator(direction, count):
        text = f"{direction} 还有 {count} 张卡片"
        return color("90", wrap_width(text, "", "", cols, max_lines=1)[0], args.use_color)

    if rows is not None and len(lines) >= rows:
        lines = lines[:max(0, rows - 1)]

    def window(top):
        visible_ids = []
        page = []
        if top and (rows is None or rows - len(lines) > 1):
            page.append(indicator("↑", top))
        for index in range(top, len(ordered)):
            tracker = ordered[index]
            remaining = rows - len(lines) - len(page) if rows is not None else None
            if remaining is not None and remaining > 1 and index < len(ordered) - 1:
                remaining -= 1  # Reserve the lower scroll indicator.
            if remaining is not None and remaining <= 0:
                break
            slot = len(visible_ids) + 1
            card = render_card(
                tracker, vibes, spin, tracker.run_id in expanded_ids, slot if interactive and slot <= 9 else None,
                remaining if not visible_ids else None, args.events, interactive, cols, args.use_color,
                selected=interactive and tracker.run_id == viewport.selected_id,
            )
            if remaining is not None and len(card) > remaining:
                break
            if visible_ids and (remaining is None or len(card) < remaining):
                page.append("")
            page.extend(card)
            visible_ids.append(tracker.run_id)
        below = len(ordered) - top - len(visible_ids)
        if below and (rows is None or len(lines) + len(page) < rows):
            page.append(indicator("↓", below))
        return page, visible_ids

    selected_index = viewport.ordered_ids.index(viewport.selected_id)
    top = min(viewport.scroll_top, selected_index) if rows is not None else 0
    page, visible_ids = window(top)
    while viewport.selected_id not in visible_ids and top < selected_index:
        top = max(top + 1, selected_index - len(visible_ids) + 1)
        page, visible_ids = window(top)
    viewport.scroll_top = top
    return "\n".join(lines + page), visible_ids


def load_runs(live_dir, since, trackers, expanded_ids, vibes, args):
    def stream_event(tracker, ts, label, message, code):
        paint = lambda c, text: color(c, text, args.use_color)
        print(f"{paint('90', ts)} {paint('36;1', tracker.tag())} {paint(code, label)} {message}", flush=True)

    legacy_checked = False
    legacy_runs = None
    try:
        names = sorted(os.listdir(live_dir))
    except OSError:
        return
    for name in names:
        if name.startswith(".") or not name.endswith(".json"):
            continue
        path = os.path.join(live_dir, name)
        meta = read_json_object(path)
        run_id = meta.get("run_id")
        status = meta.get("status", "running")
        start = meta.get("start_ts", 0)
        end = meta.get("end_ts", start)
        if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", run_id):
            continue
        if not isinstance(status, str) or not isinstance(start, int) or not isinstance(end, int):
            continue
        if args.label and args.label not in str(meta.get("label", "")).lower():
            continue

        inferred_end = False
        if status == "running" and not is_pid_alive(meta.get("pid")):
            log_path = meta.get("log_file")
            legacy_path = re.fullmatch(LEGACY_LOG_PATH, log_path) if isinstance(log_path, str) else None
            legacy = meta.get("pid_role") != "wrapper" and legacy_path is not None and legacy_path[1] == run_id
            if legacy and not legacy_checked:
                legacy_runs = active_legacy_runs()
                legacy_checked = True
            if not legacy or legacy_runs is None or run_id not in legacy_runs:
                effective = resolve_dead_run(meta, start)
                if not legacy or (time.time() - max(start, effective["end_ts"]) >= 2
                                  and (legacy_runs is not None or effective["status"] != "disconnected")):
                    meta = effective
                    status, end = meta["status"], meta["end_ts"]
                    inferred_end = True

        finished = status != "running"
        tracker = trackers.get(run_id)
        if tracker is None:
            if finished and since - end > 300:
                continue
            tracker = RunTracker(meta, args.events)
            trackers[run_id] = tracker
            if args.expand:
                expanded_ids.add(run_id)
            if args.stream:
                tracker.on_event = lambda event, t=tracker: stream_event(t, *event)
                phrase = pick(vibes, "start", tracker.seed)
                stream_event(tracker, now_str(), f"🔥 {phrase}", f"[模式={tracker.mode_dir()}]", "32;1")
        tracker.meta = meta
        tracker.meta_path = path
        tracker.inferred_end = inferred_end
        if tracker.report_path or not tracker.poll_log(finished):
            continue
        if finished and not inferred_end:
            tracker.export_report(os.path.join(live_dir, "reports"))
            if tracker.announced_end:
                continue
            tracker.announced_end = True
            if args.stream:
                code, icon, key = OUTCOMES.get(status, FAILED)
                stream_event(tracker, now_str(), f"{icon} {pick(vibes, key, tracker.seed)}", f"({stats(meta)})", code)
                if meta.get("summary"):
                    print(f"           ↳ 结论: {meta['summary']}", flush=True)
                if tracker.report_path:
                    print(f"           ↳ 归档简报: {tracker.report_path}", flush=True)

    for run_id, tracker in list(trackers.items()):
        if tracker.meta_path is None:
            continue
        try:
            os.lstat(tracker.meta_path)
        except FileNotFoundError:
            del trackers[run_id]
            expanded_ids.discard(run_id)
        except OSError:
            pass


class BoardKeys:
    ARROWS = {b"\x1b[A": b"k", b"\x1bOA": b"k", b"\x1b[B": b"j", b"\x1bOB": b"j"}

    def __init__(self):
        self.pending = b""
        self.deadline = 0

    def expire(self, now):
        if now >= self.deadline:
            self.pending = b""

    def feed(self, byte, now):
        self.expire(now)
        previous = self.pending
        sequence = previous + byte
        if byte == b"\x1b" or sequence in {b"\x1b[", b"\x1bO"}:
            self.pending = byte if byte == b"\x1b" else sequence
            self.deadline = now + 0.03
            return None
        self.pending = b""
        if len(previous) > 1:
            return self.ARROWS.get(sequence)
        return byte


def monitor(live_dir, vibes, args):
    board = args.board or not args.stream
    output_tty = sys.stdout.isatty()
    redraw_terminal = board and not args.stream and not args.once and output_tty
    interactive = redraw_terminal and sys.stdin.isatty()
    fd = sys.stdin.fileno() if interactive else None
    settings = termios.tcgetattr(fd) if interactive else None
    trackers = {}
    expanded_ids = set()
    hide_finished = False
    hide_empty_fails = not args.show_empty_fails
    since = time.time()
    next_poll = 0
    spin = 0
    redraw = False
    visible_ids = []
    slot_map = {}
    viewport = BoardViewport()
    keys = BoardKeys()
    wake_read = wake_write = old_wakeup = old_sigwinch = None
    entered_alt_screen = False

    def stop(_signum, _frame):
        raise KeyboardInterrupt

    def resize(_signum, _frame):
        nonlocal redraw
        redraw = True

    old_sigterm = signal.signal(signal.SIGTERM, stop)
    try:
        if interactive:
            tty.setcbreak(fd)
        if redraw_terminal:
            wake_read, wake_write = os.pipe()
            os.set_blocking(wake_read, False)
            os.set_blocking(wake_write, False)
            old_sigwinch = signal.signal(signal.SIGWINCH, resize)
            old_wakeup = signal.set_wakeup_fd(wake_write)
            print("\033[?1049h\033[?25l", end="", flush=True)
            entered_alt_screen = True
        read_fds = [source for source in (fd, wake_read) if source is not None]
        if args.stream:
            title = f"📡 codex-whip 瀑布流日志模式 — 已载入 {len(vibes['cooking'])} 条动态短语（Ctrl+C 退出）"
            print(color("1;36", title, args.use_color), flush=True)

        while True:
            if time.monotonic() >= next_poll:
                load_runs(live_dir, since, trackers, expanded_ids, vibes, args)
                next_poll = time.monotonic() + 0.5
                spin += 1
                redraw = True

            if board and redraw:
                size = None
                if output_tty:
                    try:
                        cols, rows = os.get_terminal_size(sys.stdout.fileno())
                    except OSError:
                        cols, rows = 100, 30
                    size = (cols or 100, (rows or 30) if redraw_terminal else None)
                frame, visible_ids = render_board(
                    trackers, vibes, spin, args, expanded_ids, hide_finished, interactive, size, viewport,
                    hide_empty_fails=hide_empty_fails,
                )
                slot_map = dict(enumerate(visible_ids[:9], 1))
                print("\033[H\033[J" + frame if redraw_terminal else frame,
                      end="" if redraw_terminal else "\n", flush=True)
                redraw = False

            if args.once:
                return
            now = time.monotonic()
            delay = max(0, next_poll - now)
            if not read_fds:
                time.sleep(delay)
                continue
            keys.expire(now)
            if keys.pending:
                delay = min(delay, keys.deadline - now)
            try:
                ready, _, _ = select.select(read_fds, [], [], delay)
                if wake_read in ready:
                    os.read(wake_read, 4096)
                    redraw = True
                    continue
                if fd not in ready:
                    continue
                key = keys.feed(os.read(fd, 1), time.monotonic())
            except (InterruptedError, BlockingIOError):
                continue
            if key is None:
                continue
            if key in (b"", b"q", b"\x03"):
                print()
                return
            if key in b"123456789":
                run_id = slot_map.get(int(key))
                if run_id is not None:
                    viewport.selected_id = run_id
                    viewport.follow_top = key == b"1" and viewport.scroll_top == 0
                    expanded_ids.symmetric_difference_update([run_id])
            elif key in (b"j", b"k"):
                viewport.move(1 if key == b"j" else -1)
                if viewport.ordered_ids:
                    at_top = viewport.selected_id == viewport.ordered_ids[0]
                    if key == b"j" and not at_top:
                        viewport.follow_top = False
                    elif key == b"k" and at_top:
                        viewport.follow_top = True
            elif key == b"t":
                viewport.follow_top = True
                viewport.scroll_top = 0
            elif key in (b"\r", b"\n", b" "):
                if viewport.selected_id is not None:
                    expanded_ids.symmetric_difference_update([viewport.selected_id])
            elif key == b"a":
                if expanded_ids.issuperset(visible_ids):
                    expanded_ids.clear()
                else:
                    expanded_ids.update(visible_ids)
            elif key == b"c":
                hide_finished = not hide_finished
            elif key == b"e":
                hide_empty_fails = not hide_empty_fails
            redraw = True
    except KeyboardInterrupt:
        print(color("90", "\n👋 调度大屏已收工。", args.use_color), flush=True)
    finally:
        try:
            if old_wakeup is not None:
                signal.set_wakeup_fd(old_wakeup)
            if old_sigwinch is not None:
                signal.signal(signal.SIGWINCH, old_sigwinch)
            for source in (wake_read, wake_write):
                if source is not None:
                    os.close(source)
        finally:
            try:
                if entered_alt_screen:
                    print("\033[?25h\033[?1049l", end="", flush=True)
            finally:
                if settings is not None:
                    # On macOS, restoring canonical mode without a flush sets PENDIN.
                    termios.tcsetattr(fd, termios.TCSAFLUSH, settings)
                signal.signal(signal.SIGTERM, old_sigterm)


def main(builtin_vibes, user_vibes, argv=None, live_dir=LIVE_DIR):
    parser = argparse.ArgumentParser(
        prog="watch_codex.sh",
        epilog=f"Custom phrase corpus: {user_vibes}\nPer-task archived timelines: {live_dir}/reports/",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument("--board", action="store_true", help="Per-task card board view (default)")
    parser.add_argument("--stream", action="store_true", help="Append-only scrolling event stream view")
    parser.add_argument("--label", default="", help="Only show tasks whose label matches substring")
    parser.add_argument("--events", type=int, default=MAX_CARD_EVENTS,
                        help=f"Max recent events per card in board mode (default: {MAX_CARD_EVENTS})")
    parser.add_argument("--expand", action="store_true", help="Expand all task cards on startup")
    parser.add_argument("--show-empty-fails", action="store_true", help="Show empty quick-fail cards on startup")
    parser.add_argument("--no-color", action="store_true", help="Disable ANSI colors")
    parser.add_argument("--once", action="store_true", help="Render one snapshot and exit")
    args = parser.parse_args(argv)
    args.label = args.label.strip().lower()
    args.events = max(1, args.events)
    args.use_color = sys.stdout.isatty() and not args.no_color

    os.makedirs(live_dir, exist_ok=True)
    monitor(live_dir, load_vibes(builtin_vibes, user_vibes), args)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], sys.argv[3:])
