import errno
import fcntl
import json
import os
from pathlib import Path
import pty
import re
import select
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/codex-whip/scripts"
WRAPPER = SCRIPTS / "watch_codex.sh"
BUILTIN_VIBES = SCRIPTS.parent / "resources/vibes.zh.json"
sys.path.insert(0, str(SCRIPTS))
import watch_codex as watch

WATCH = """
import sys
import watch_codex
watch_codex.main(sys.argv[1], sys.argv[2], sys.argv[3:])
"""

PUBLISH = """
import json
import sys
import watch_codex

link = watch_codex.os.link
flock = watch_codex.fcntl.flock

def await_publish():
    print("ready", flush=True)
    if not sys.stdin.readline():
        raise RuntimeError("publication gate closed")

def gated_link(temp_path, out_path):
    await_publish()
    link(temp_path, out_path)

def gated_flock(fd, operation):
    await_publish()
    flock(fd, operation)

if sys.argv[3] == "empty":
    watch_codex.fcntl.flock = gated_flock
else:
    watch_codex.os.link = gated_link
tracker = watch_codex.RunTracker(json.loads(sys.argv[1]))
tracker.export_report(sys.argv[2])
print(tracker.report_path, flush=True)
"""


class WatchFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.live = self.temp / "live"
        self.live.mkdir()
        self.reports = self.live / "reports"
        self.env = dict(os.environ, PYTHONPATH=str(SCRIPTS), CODEX_WHIP_HOME=str(self.temp),
                        CODEX_WHIP_LIVE_DIR=str(self.live))

    def write_meta(self, meta):
        path = self.live / f"{meta['run_id']}.json"
        pending = path.with_suffix(".tmp")
        pending.write_text(json.dumps(meta), encoding="utf-8")
        pending.replace(path)

    def make_run(self, run_id, log="", **fields):
        log_file = self.temp / f"{run_id}.log"
        log_file.write_bytes(log.encode("utf-8") if isinstance(log, str) else log)
        meta = dict(run_id=run_id, label=run_id, log_file=str(log_file), start_ts=int(time.time()),
                    status="running", model="gpt-6.2-sol", effort="high", workdir="/work/example")
        meta.update(fields)
        self.write_meta(meta)
        return meta

    def command(self, *args):
        return [sys.executable, "-c", WATCH, str(BUILTIN_VIBES),
                str(self.temp / "vibes.json"), *args]

    def snapshot(self, *args):
        result = subprocess.run(self.command("--once", "--no-color", *args), env=self.env,
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertNotIn("\x1b", result.stdout)
        return result.stdout

    @staticmethod
    def close_process(process):
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=5)


class WatchTests(WatchFixture):
    def test_ghost_pruning_requires_enoent_after_a_successful_scan(self):
        self.make_run("ghost")
        path = self.live / "ghost.json"
        trackers, expanded = {}, set()
        args = mock.Mock(label="", events=5, expand=True, stream=False)

        def poll():
            watch.load_runs(self.live, time.time(), trackers, expanded, watch.DEFAULT_VIBES, args)

        poll()
        ghost = trackers["ghost"]
        self.assertEqual(Path(ghost.meta_path), path)
        with mock.patch.object(watch, "open_regular_readonly", side_effect=OSError(errno.EAGAIN, "try again")):
            poll()
        self.assertIs(trackers["ghost"], ghost)
        self.assertIn("ghost", expanded)
        for broken_json in ("", "{"):
            path.write_text(broken_json, encoding="utf-8")
            poll()
            self.assertIs(trackers["ghost"], ghost)
        path.unlink()
        with mock.patch.object(watch.os, "listdir", side_effect=OSError(errno.EIO, "scan failed")):
            poll()
        self.assertIs(trackers["ghost"], ghost)
        with mock.patch.object(watch.os, "lstat", side_effect=PermissionError(errno.EACCES, "unreadable")):
            poll()
        self.assertIs(trackers["ghost"], ghost)
        poll()
        self.assertNotIn("ghost", trackers)
        self.assertNotIn("ghost", expanded)

    def test_inferred_end_never_archives_before_authoritative_violation(self):
        now = int(time.time())
        receipt = self.temp / "result.json"
        receipt.write_text('{"status":"done","summary":"worker reported success"}', encoding="utf-8")
        meta = self.make_run("scope", "exec\nlast command\n", pid=2 ** 30, pid_role="wrapper",
                             result_file=str(receipt))
        trackers, expanded = {}, set()
        args = mock.Mock(label="", events=5, expand=False, stream=False)
        open_file = watch.open_regular_readonly

        def transient_receipt(path):
            if path == str(receipt):
                raise OSError(errno.EAGAIN, "receipt temporarily unavailable")
            return open_file(path)

        def poll():
            watch.load_runs(self.live, now, trackers, expanded, watch.DEFAULT_VIBES, args)

        with mock.patch.object(watch, "open_regular_readonly", side_effect=transient_receipt):
            poll()
        tracker = trackers["scope"]
        self.assertTrue(tracker.inferred_end)
        self.assertEqual(tracker.meta["status"], "disconnected")
        self.assertFalse(self.reports.exists())
        poll()
        self.assertTrue(tracker.inferred_end)
        self.assertEqual(tracker.meta["status"], "done")
        self.assertFalse(self.reports.exists())

        self.write_meta(dict(meta, status="violation", exit_code=3, end_ts=now))
        poll()
        self.assertFalse(tracker.inferred_end)
        archive = Path(tracker.report_path).read_text(encoding="utf-8")
        self.assertIn("**Outcome**: `violation` (exit=`3`", archive)
        self.assertIn("last command", archive)

    def test_pid_probe_treats_unknown_and_permission_denied_as_alive(self):
        with mock.patch.object(watch.os, "kill") as check:
            for pid in (None, False, True, 0, -1, "9"):
                self.assertTrue(watch.is_pid_alive(pid))
            check.assert_not_called()
            self.assertTrue(watch.is_pid_alive(9))
            check.assert_called_once_with(9, 0)
            check.side_effect = PermissionError
            self.assertTrue(watch.is_pid_alive(9))
            check.side_effect = ProcessLookupError
            self.assertFalse(watch.is_pid_alive(9))

    def test_dead_pid_recovers_receipt_without_mutating_live_json(self):
        worker = subprocess.Popen([sys.executable, "-c", "pass"])
        self.addCleanup(self.close_process, worker)
        self.assertEqual(worker.wait(timeout=5), 0)
        now = int(time.time())
        receipt = self.temp / "result.json"
        receipt.write_text(json.dumps({"status": "done", "summary": "已完成" + "复" * 200}), encoding="utf-8")
        os.utime(receipt, (now - 17, now - 17))
        self.make_run("recovered", "codex\n已核对输出。\n", start_ts=now - 90, pid=worker.pid,
                      result_file=str(receipt))
        path = self.live / "recovered.json"
        original = path.read_bytes()
        output = self.snapshot()
        self.assertIn("运行中: 0 · 已结束: 1", output)
        self.assertIn("status=done · exit=? · 1m13s", output)
        self.assertIn("↳ 结论: 已完成" + "复" * 177, output)
        self.assertNotIn("复" * 178, output)
        self.assertEqual(path.read_bytes(), original)

        os.utime(receipt, (now - 301, now - 301))
        self.assertNotIn("recovered", self.snapshot())
        self.assertEqual(path.read_bytes(), original)

    def test_dead_pid_without_terminal_receipt_is_disconnected(self):
        now = int(time.time())
        receipt = self.temp / "result.json"
        receipt.write_text('{"status":"running"}', encoding="utf-8")
        meta = self.make_run("disconnected", "codex\n最后一条日志。\n", start_ts=now - 258,
                             pid=2 ** 30, result_file=str(receipt))
        os.utime(meta["log_file"], (now - 10, now - 10))
        original = (self.live / "disconnected.json").read_bytes()
        for _ in range(2):
            output = self.snapshot()
            self.assertIn("运行中: 0 · 已结束: 1 · 告警/待决: 1", output)
            self.assertIn("⚠️ disconnected", output)
            self.assertIn("status=disconnected · exit=? · 4m08s", output)
            self.assertNotIn("🔥 disconnected", output)
        self.assertEqual((self.live / "disconnected.json").read_bytes(), original)

    def test_legacy_writer_pid_does_not_displace_a_live_supervisor(self):
        run_id = "codex-whip.Abc012"
        meta = self.make_run(run_id, pid=2 ** 30, start_ts=int(time.time()) - 120,
                             log_file=f"/tmp/{run_id}/raw.log")
        args = mock.Mock(label="", events=5, expand=False, stream=False)
        trackers = {}
        with mock.patch.object(watch, "active_legacy_runs", return_value={run_id}) as scan:
            watch.load_runs(self.live, time.time(), trackers, set(), watch.DEFAULT_VIBES, args)
        scan.assert_called_once_with()
        self.assertEqual(trackers[run_id].meta["status"], "running")

        with mock.patch.object(watch, "active_legacy_runs", return_value=set()):
            watch.load_runs(self.live, time.time(), trackers, set(), watch.DEFAULT_VIBES, args)
        self.assertEqual(trackers[run_id].meta["status"], "disconnected")
        self.assertEqual(trackers[run_id].meta["duration_sec"], 0)

        self.write_meta(dict(meta, pid_role="wrapper"))
        with mock.patch.object(watch, "active_legacy_runs", return_value={run_id}) as scan:
            watch.load_runs(self.live, time.time(), trackers, set(), watch.DEFAULT_VIBES, args)
        scan.assert_not_called()
        self.assertEqual(trackers[run_id].meta["status"], "disconnected")
        self.assertTrue(trackers[run_id].inferred_end)

    def test_legacy_supervisor_scan_only_matches_worker_arguments(self):
        processes = mock.Mock(stdout=(
            " /usr/bin/python3 - /work/with spaces /tmp/codex-whip.Abc012/raw.log 600 codex exec\n"
            "python3.9 - /work /tmp/codex-whip.Abc013/raw.log 0 codex exec\n"
            "tail /tmp/codex-whip.Abc014/raw.log\n"
            "python3 - /work /tmp/codex-whip.Abc015/raw.log not-a-timeout\n"
        ))
        with mock.patch.object(watch.subprocess, "run", return_value=processes):
            self.assertEqual(watch.active_legacy_runs(), {"codex-whip.Abc012", "codex-whip.Abc013"})
        with mock.patch.object(watch.subprocess, "run", side_effect=PermissionError):
            self.assertIsNone(watch.active_legacy_runs())

    def test_legacy_writer_without_process_listing_requires_a_terminal_receipt(self):
        run_id = "codex-whip.Abc012"
        now = int(time.time())
        receipt = self.temp / "result.json"
        self.make_run(run_id, pid=2 ** 30, start_ts=now - 400, log_file=f"/tmp/{run_id}/raw.log",
                      result_file=str(receipt))
        args = mock.Mock(label="", events=5, expand=False, stream=False)
        trackers = {}
        with mock.patch.object(watch, "active_legacy_runs", return_value=None):
            watch.load_runs(self.live, now, trackers, set(), watch.DEFAULT_VIBES, args)
            self.assertEqual(trackers[run_id].meta["status"], "running")

            receipt.write_text('{"status":"done","summary":"complete"}', encoding="utf-8")
            os.utime(receipt, (now - 5, now - 5))
            watch.load_runs(self.live, now, trackers, set(), watch.DEFAULT_VIBES, args)
        self.assertEqual(trackers[run_id].meta["status"], "done")
        self.assertEqual(trackers[run_id].meta["end_ts"], now - 5)

    def test_activity_classification_and_targets(self):
        tracker = watch.RunTracker(self.make_run("activities"))
        self.assertEqual((tracker.activity, tracker.activity_target, tracker.activity_seq), ("think", "", 0))
        cases = (
            ("exec\nrg needle /work/fixture/worker.py", "read", "worker.py"),
            ("exec\ncat /work/fixture/worker.py", "read", "worker.py"),
            ("exec\nsed -i '' /work/fixture/module.ts", "edit", "module.ts"),
            ("apply patch\npatch: completed\nM /work/fixture/worker.py", "edit", "worker.py"),
            ("diff --git a/src/a.js b/src/a.js", "edit", "a.js"),
            ('diff --git "a/src/file space.js" "b/src/file space.js"', "edit", "file space.js"),
            ("exec\ngit diff --check", "test", ""),
            ("exec\npython3 -m unittest verify_long_regression_case_for_watch.py", "test", "verify_long_regression_case_for_watch.py"[:24]),
            ("exited 1 in 10ms:", "debug", "verify_long_regression_case_for_watch.py"[:24]),
            ("exec\nssh test-host 'pytest /work/fixture/worker.py'", "remote", ""),
            ("exec\nNVIDIA-SMI", "remote", ""),
            ("exec\npython train.py", "remote", ""),
            ("web_run started", "web", "第1次"),
            ("web_search started", "web", "第2次"),
            ("web_run (completed)", "web", "第2次"),
            ("codex", "think", ""),
            ("Mentioning web_search in commentary.", "think", ""),
            ("exec\ncat https://test.invalid/remote.py TOKEN=secret.py /work/fixture/config.md", "read", "config.md"),
            ("thinking", "think", ""),
        )
        for log, activity, target in cases:
            with self.subTest(log=log):
                before = tracker.activity, tracker.activity_target
                seq = tracker.activity_seq
                for line in log.splitlines():
                    tracker.parse_line(line.encode("utf-8"))
                self.assertEqual((tracker.activity, tracker.activity_target), (activity, target))
                if log != "apply patch\npatch: completed\nM /work/fixture/worker.py":
                    self.assertEqual(tracker.activity_seq, seq + (before != (activity, target)))

    def test_activity_phrase_cycles_through_combinations(self):
        tracker = watch.RunTracker(self.make_run("read-phrases", start_ts=0))
        tracker.set_activity("read", "example.py")
        vibes = watch.load_vibes(BUILTIN_VIBES, None)
        parts = vibes["activity_parts"]["read"]
        count = len(parts["prefixes"]) * len(parts["verbs"]) * len(parts["suffixes"])
        phrases = [watch.compose_running_phrase(tracker, vibes, slot * 20) for slot in range(count)]
        self.assertEqual(len(set(phrases)), count)
        self.assertEqual(phrases[0], watch.compose_running_phrase(tracker, vibes, 19))
        self.assertEqual(phrases[0], watch.compose_running_phrase(tracker, vibes, count * 20))
        self.assertTrue(all("example.py" in phrase and "  " not in phrase and "中中" not in phrase for phrase in phrases))
        tracker.seed += 1
        self.assertNotEqual(phrases[0], watch.compose_running_phrase(tracker, vibes, 0))
        tracker.activity_seq += 1
        self.assertNotEqual(phrases[1], watch.compose_running_phrase(tracker, vibes, 20))

    def test_activity_parts_merge_and_legacy_cooking_override(self):
        tracker = watch.RunTracker(self.make_run("custom"))
        tracker.set_activity("read")
        user_vibes = self.temp / "vibes.json"
        user_vibes.write_text(json.dumps({"mode": "replace", "cooking": ["我的状态文案"]}), encoding="utf-8")
        vibes = watch.load_vibes(BUILTIN_VIBES, user_vibes)
        self.assertEqual(watch.compose_running_phrase(tracker, vibes, time.time()), "我的状态文案")

        custom = {"default_target": "说明文档", "prefixes": ["拿着稿纸", "拿着稿纸"],
                  "verbs": ["核对{target}中", "{invalid}", "{target!r}"], "suffixes": ["中"]}
        for mode in ("append", "replace"):
            with self.subTest(mode=mode):
                user_vibes.write_text(json.dumps({"mode": mode, "activity_parts": {"read": custom}}), encoding="utf-8")
                vibes = watch.load_vibes(BUILTIN_VIBES, user_vibes)
                parts = vibes["activity_parts"]["read"]
                self.assertEqual(parts["prefixes"].count("拿着稿纸"), 1)
                self.assertNotIn("{invalid}", parts["verbs"])
                self.assertNotIn("{target!r}", parts["verbs"])
                self.assertTrue(vibes["activity_parts"]["test"]["verbs"])
                if mode == "replace":
                    self.assertEqual(watch.compose_running_phrase(tracker, vibes, time.time()), "拿着稿纸核对说明文档中")
                else:
                    self.assertGreater(len(parts["prefixes"]), 1)
        fallback = watch.load_vibes(None, None)
        self.assertEqual(set(fallback["activity_parts"]), set(watch.ACTIVITY_LABELS))

    def test_appended_cooking_interleaves_with_activity_phrases(self):
        recorder = watch.RunTracker(self.make_run("append", start_ts=0))
        recorder.set_activity("read", "fixture.py")
        user_vibes = self.temp / "vibes.json"
        custom = ["看着小钟等一等", "捧着手账记进展"]
        builtin_repeat = watch.read_json_object(BUILTIN_VIBES)["cooking"][0]
        user_vibes.write_text(json.dumps({"mode": "append", "cooking": [builtin_repeat, *custom, custom[0]]}),
                              encoding="utf-8")
        vibes = watch.load_vibes(BUILTIN_VIBES, user_vibes)
        phrases = [watch.compose_running_phrase(recorder, vibes, slot * 20) for slot in range(8)]
        self.assertCountEqual([phrases[3], phrases[7]], custom)
        self.assertTrue(all("fixture.py" in phrase for i, phrase in enumerate(phrases) if i not in (3, 7)))
        self.assertNotIn(builtin_repeat, phrases)

    def test_quiet_wait_uses_regular_log_mtime_even_with_a_live_pid(self):
        now = int(time.time())
        meta = self.make_run("quiet", "exec\nssh test-host nvidia-smi\n", pid=os.getpid(), start_ts=now - 360)
        os.utime(meta["log_file"], (now - 120, now - 120))
        tracker = watch.RunTracker(meta)
        self.assertTrue(tracker.poll_log())
        self.assertEqual(tracker.last_log_mtime, now - 120)
        vibes = watch.load_vibes(BUILTIN_VIBES, None)
        self.assertNotIn("静默等待输出", watch.compose_running_phrase(tracker, vibes, now - 1))
        phrase = "静默等待输出（查看远端任务 · 已 2m 无新日志）"
        self.assertEqual(watch.compose_running_phrase(tracker, vibes, now), phrase)
        self.assertIn("运行中: 1", self.snapshot())
        self.assertIn("静默等待输出（查看远端任务", self.snapshot())

    def test_wrapper_relative_and_absolute_symlink_chain(self):
        bin_dir = self.temp / "test bin"
        bin_dir.mkdir()
        absolute_link = self.temp / "monitor"
        absolute_link.symlink_to(WRAPPER)
        relative_link = bin_dir / "codex-watch"
        relative_link.symlink_to(Path("..") / absolute_link.name)
        env = dict(self.env, PATH=os.pathsep.join((str(bin_dir), "/bin", self.env["PATH"])))
        result = subprocess.run(["codex-watch", "--help"], cwd=self.temp, env=env,
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--expand", result.stdout)
        self.assertIn(str(self.temp / "vibes.json"), result.stdout)
        self.assertIn(str(self.reports), result.stdout)

    def test_todo_after_commentary_and_status_aliases(self):
        meta = self.make_run(
            "aliases",
            "codex\n先核对日志和任务状态。\n同一段的后续正文。\n"
            "[TODO] ✓ A | ✔ B ｜ [x] C | [X] D | ◐ E | [-] F | [~] G | [>] H | ▶ I | → J | ○ K | [ ] L\n"
            "\n另一段的第一行。\n这一行省略。\n\n最新一段。\n",
        )
        tracker = watch.RunTracker(meta)
        self.assertTrue(tracker.poll_log())
        self.assertEqual(tracker.steps, list(zip("✓✓✓✓◐◐◐◐◐◐○○", "ABCDEFGHIJKL")))
        self.assertEqual(list(tracker.stage_notes), ["先核对日志和任务状态。", "另一段的第一行。", "最新一段。"])
        self.assertEqual([event[2] for event in tracker.events],
                         ["先核对日志和任务状态。", "另一段的第一行。", "最新一段。"])

    def test_multiline_replacement_fences_and_unmarked_lists(self):
        meta = self.make_run(
            "fences",
            "[TODO] ○ outside\ncodex\n- [x] ordinary\n"
            "[TODO] ○ old\n````text\nexec\ncodex\n[TODO] ✓ inside\n```\n[TODO] ✓ still inside\n````\n"
            "[TODO]\n- [x] first\n◐ second\n- [ ] third\n继续说明。\n"
            "[TODO] invalid | invalid\n"
            "[TODO]\nregular text ends the empty list\n",
        )
        tracker = watch.RunTracker(meta)
        self.assertTrue(tracker.poll_log())
        self.assertEqual(tracker.steps, [("✓", "first"), ("◐", "second"), ("○", "third")])
        self.assertEqual(tracker.cmd_count, 0)
        self.assertFalse(any("inside" in event[2] for event in tracker.events))
        self.assertEqual(watch.parse_step("○ third"), ("○", "third"))

    def test_explicit_commentary_boundaries(self):
        for boundary in (
            "exec", "apply patch", "file update", "file update:", "thinking", "patch: modified a.py",
            "diff --git a/a.py b/a.py", "user", "tokens used", "--------", "workdir: /work", "model: sol", "provider: test",
            "approval: never", "sandbox: read-only", "reasoning effort: high", "session id: example", "{",
        ):
            with self.subTest(boundary=boundary):
                meta = self.make_run("boundary", f"codex\n[TODO]\n- [ ] kept\n{boundary}\n[TODO] ✓ ignored\n")
                tracker = watch.RunTracker(meta)
                self.assertTrue(tracker.poll_log())
                self.assertEqual(tracker.steps, [("○", "kept")])
                self.assertFalse(tracker.in_codex_text)
                self.assertIsNone(tracker.pending_steps)

    def test_patch_sections_do_not_leak_into_stage_events(self):
        self.make_run(
            "patch-log",
            "codex\n正在更新测试。\napply patch\n*** Begin Patch\n*** Update File: example.py\n"
            "*** End Patch\nfile update:\n\ndiff --git a/example.py b/example.py\n"
            "@@ -1,2 +1,2 @@\n-class Before:\n\n+class After:\n"
            "thinking\n读取补丁输出。\ncodex\n更新完成。\n",
        )
        for flags in ((), ("--expand",), ("--stream",)):
            with self.subTest(flags=flags):
                output = self.snapshot(*flags)
                if flags:
                    notes = [line.split(watch.STAGE_EVENT, 1)[1].strip() for line in output.splitlines()
                             if watch.STAGE_EVENT in line]
                else:
                    notes = re.findall(r"^│  [✓◐] (.+)$", output, re.MULTILINE)
                self.assertEqual(notes, ["正在更新测试。", "更新完成。"])
                self.assertNotIn("-class Before", output)
                self.assertNotIn("+class After", output)

    def test_inline_triple_backticks_do_not_open_a_fence(self):
        command = "ssh example check a command longer than its display hint"
        meta = self.make_run(
            "inline-code",
            f"codex\n```foo```\n[TODO] ✓ kept\nexec\n{command}\n"
            "codex\n恢复进展。\n[TODO] ◐ updated\nexec\n" + command + "\n",
        )
        tracker = watch.RunTracker(meta)
        self.assertTrue(tracker.poll_log())
        self.assertEqual(tracker.steps, [("◐", "updated")])
        self.assertEqual(tracker.cmd_count, 2)
        self.assertEqual(tracker.last_action, f"执行 `{command[:34]}`")
        self.assertNotIn("ssh example", self.snapshot())
        self.assertIn(f"最近: 执行 `{command[:34]}`", self.snapshot("--expand"))

    def test_deeply_nested_json_does_not_crash_snapshot(self):
        depth = sys.getrecursionlimit() + 100
        nested = '{"nested":' + "[" * depth + "0" + "]" * depth + "}"
        receipt = self.temp / "deep-result.json"
        for path in (self.live / "deep-meta.json", self.temp / "vibes.json", receipt):
            path.write_text(nested, encoding="utf-8")
        self.make_run("valid", "codex\n继续处理。\n", status="done",
                      result_file=str(receipt), summary="fallback summary")
        self.assertIn("继续处理。", self.snapshot())
        self.assertIn("fallback summary", (self.reports / "valid-valid.md").read_text(encoding="utf-8"))

    def test_split_todo_prefix_and_utf8_bytes(self):
        meta = self.make_run("split", b"codex\n[TO")
        log = Path(meta["log_file"])
        tracker = watch.RunTracker(meta)
        self.assertTrue(tracker.poll_log())
        self.assertEqual(tracker.byte_buf, b"[TO")
        icon = "◐".encode("utf-8")
        for chunk in (b"DO] " + icon[:1], icon[1:2], icon[2:] + " 实现".encode("utf-8")):
            with log.open("ab") as output:
                output.write(chunk)
            self.assertTrue(tracker.poll_log())
            self.assertEqual(tracker.steps, [])
        with log.open("ab") as output:
            output.write(b"\n")
        self.assertTrue(tracker.poll_log())
        self.assertEqual(tracker.byte_buf, b"")
        self.assertEqual(tracker.steps, [("◐", "实现")])
        self.assertEqual(tracker.offset, log.stat().st_size)

    def test_once_flushes_finished_multiline_todo_and_archives_tail(self):
        todo = self.make_run("todo", "codex\n开始处理。\n[TODO]\n- [x] 读取\n- [~] 验证\n- [ ] 交付",
                             status="done", summary="阶段结论")
        single = self.make_run("single", "codex\n[TODO] ✓ 单行末尾", status="done")
        tail = self.make_run("tail", "exec\nlast command without newline", status="done")
        running = self.make_run("running", "codex\n[TODO] ✓ 尚未提交")
        board = self.snapshot()
        self.assertIn("1/3 步", board)
        for item in ("✓ 读取", "◐ 验证", "○ 交付", "↳ 结论: 阶段结论", "✓ 单行末尾"):
            self.assertIn(item, board)
        self.assertNotIn("尚未提交", board)
        self.assertIn(todo["log_file"], board)
        self.assertIn(single["log_file"], board)
        self.assertIn(running["log_file"], board)
        self.assertIn(tail["log_file"], board)
        self.assertIn("last command without newline",
                      (self.reports / "tail-tail.md").read_text(encoding="utf-8"))

    def test_once_legacy_collapsed_and_expanded(self):
        todo = self.make_run("todo", "codex\n核对旧日志。\n[TODO] ✓ 读取 | ◐ 对照\n")
        self.make_run(
            "legacy", "exec\n/bin/zsh -lc 'ssh example status' in /work/example\n"
            "exec\n/bin/bash -lc 'sed -n 1p example.txt' in /work/example\n"
            "codex\n已完成首轮准备。\n\n正在核对结果。\n\n即将提交结论。\n",
        )
        self.make_run("count", "exec\nexample command\n")
        self.make_run("waiting")
        collapsed = self.snapshot("--label", " LEGACY ")
        self.assertIn("│  ✓ 已完成首轮准备。", collapsed)
        self.assertIn("│  ✓ 正在核对结果。", collapsed)
        self.assertIn("│  ◐ 即将提交结论。", collapsed)
        self.assertIn("详情: 2 条命令", collapsed)
        default_board = self.snapshot()
        expanded_board = self.snapshot("--expand")
        self.assertIn("✓ 读取", default_board)
        self.assertIn("◐ 对照", default_board)
        self.assertIn("1/2 步", expanded_board)
        self.assertIn(todo["log_file"], expanded_board)
        for command in ("ssh example status", "sed -n 1p example.txt"):
            self.assertNotIn(command, default_board)
            self.assertIn(command, expanded_board)
        self.assertIn("⏳ 已执行 1 条命令", self.snapshot("--label", "count"))
        self.assertIn("⏳ 等待首个执行动作输出", self.snapshot("--label", "waiting"))
        self.assertIn("⚙ 执行命令: ssh example status", self.snapshot("--stream", "--label", "legacy"))

    def test_once_filters_only_empty_quick_failures(self):
        for duration in (0, 1, 2):
            self.make_run(f"bounce-{duration}", status="failed", duration_sec=duration)
        self.make_run("failure-command", "exec\nrun tests\n", status="failed", duration_sec=1)
        self.make_run("failure-notes", "codex\n已记录错误。\n", status="failed", duration_sec=1)
        self.make_run("failure-steps", "codex\n[TODO] ◐ 验证\n", status="failed", duration_sec=1)
        self.make_run("failure-summary", status="failed", duration_sec=1, summary="测试失败")
        self.make_run("failure-long", status="failed", duration_sec=3)
        self.make_run("failure-string-duration", status="failed", duration_sec="1")
        self.make_run("failure-bool-duration", status="failed", duration_sec=True)
        self.make_run("failure-negative-duration", status="failed", duration_sec=-1)
        self.make_run("failure-missing-duration", status="failed")
        self.make_run("failure-tokens", status="failed", duration_sec=1, tokens="120")
        for status in ("ask", "timeout", "violation"):
            self.make_run(f"result-{status}", status=status, duration_sec=1)

        board = self.snapshot()
        self.assertIn("已隐藏空错(3) · --show-empty-fails", board)
        for suffix in ("command", "notes", "steps", "summary", "long", "string-duration",
                       "bool-duration", "negative-duration", "missing-duration", "tokens"):
            self.assertIn(f"💥 failure-{suffix} ·", board)
        for status in ("ask", "timeout", "violation"):
            self.assertIn(f"result-{status} ·", board)
        unfiltered = self.snapshot("--show-empty-fails")
        self.assertNotIn("已隐藏空错", unfiltered)
        for duration in (0, 1, 2):
            self.assertNotIn(f"bounce-{duration}", board)
            self.assertIn(f"💥 bounce-{duration} ·", unfiltered)
        self.assertIn("(status=failed ·", self.snapshot("--stream", "--label", "bounce-0"))

    def test_event_limits_and_full_archive(self):
        total = 235
        meta = self.make_run("long", "".join(f"exec\ncommand-{i:03d}\n" for i in range(total)),
                             status="done")
        tracker = watch.RunTracker(meta)
        self.assertTrue(tracker.poll_log(finished=True))
        self.assertEqual(tracker.cmd_count, total)
        self.assertEqual(len(tracker.events), 200)
        for limit, flags in ((5, ()), (2, ("--events", "2")), (210, ("--events", "210"))):
            with self.subTest(limit=limit):
                board = self.snapshot("--expand", *flags)
                self.assertEqual(board.count(watch.COMMAND_EVENT), limit)
                self.assertIn(f"command-{total - limit:03d}", board)
                self.assertNotIn(f"command-{total - limit - 1:03d}", board)
                self.assertIn(f"详情: {total} 条命令", board)
        archive = (self.reports / "long-long.md").read_text(encoding="utf-8")
        self.assertEqual(archive.count(watch.COMMAND_EVENT), total)
        self.assertIn("command-000", archive)
        self.assertIn("command-234", archive)

    def test_first_writer_wins_with_two_export_processes(self):
        self.check_concurrent_reports(empty_archive=False)

    def test_first_writer_wins_when_recovering_empty_archive(self):
        self.check_concurrent_reports(empty_archive=True)

    def check_concurrent_reports(self, *, empty_archive):
        meta = self.make_run("race", "exec\nverify specimen\n", status="done")
        published = self.reports / "race-race.md"
        if empty_archive:
            self.reports.mkdir()
            published.touch()
        mode = "empty" if empty_archive else "new"
        processes = []
        for summary in ("first receipt", "second receipt"):
            process = subprocess.Popen(
                [sys.executable, "-c", PUBLISH, json.dumps(dict(meta, summary=summary)), str(self.reports), mode],
                env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            self.addCleanup(self.close_process, process)
            processes.append(process)

        for process in processes:
            self.assertTrue(select.select([process.stdout], [], [], 5)[0])
            self.assertEqual(process.stdout.readline().strip(), "ready")
        if empty_archive:
            self.assertEqual(published.stat().st_size, 0)
        else:
            self.assertFalse(published.exists())
        self.assertEqual(len(list(self.reports.glob("*.tmp"))), 2)

        first_content = None
        for process in processes:
            stdout, stderr = process.communicate("publish\n", timeout=5)
            self.assertEqual(process.returncode, 0, stderr)
            self.assertEqual(Path(stdout.strip()), published)
            content = published.read_bytes()
            if first_content is None:
                first_content = content
                self.assertIn(b"first receipt", content)
                self.assertIn(b"verify specimen", content)
            self.assertEqual(content, first_content)
        self.assertEqual(list(self.reports.iterdir()), [published])

    def test_symlinks_fifos_and_directories_are_skipped(self):
        original = self.make_run("original", "codex\n[TODO] ✓ actual data\n")
        meta_target = self.temp / "hidden.json"
        (self.live / "original.json").replace(meta_target)
        (self.live / "link.json").symlink_to(meta_target)
        os.mkfifo(self.live / "fifo.json")
        (self.live / "dir.json").mkdir()
        fifo = self.temp / "log.fifo"
        os.mkfifo(fifo)
        link = self.temp / "log.link"
        link.symlink_to(original["log_file"])
        for name, target in (("fifo-log", fifo), ("symlink-log", link), ("dir-log", self.live)):
            self.make_run(name, status="done", log_file=str(target))

        receipt = self.temp / "receipt.json"
        receipt.write_text('{"summary":"untrusted receipt from symlink"}', encoding="utf-8")
        result_link = self.temp / "receipt-link.json"
        result_link.symlink_to(receipt)
        self.make_run("safe-log", "exec\nhello\n", status="done",
                      result_file=str(result_link), summary="fallback receipt")
        board = self.snapshot()
        self.assertNotIn("actual data", board)
        self.assertNotIn("[original", board)
        self.assertNotIn("untrusted receipt", board)
        self.assertIn("fallback receipt", board)
        reports = list(self.reports.glob("*.md"))
        self.assertEqual([path.name for path in reports], ["safe-log-safe-log.md"])
        self.assertIn("fallback receipt", reports[0].read_text(encoding="utf-8"))

    def test_retryable_log_open_waits_before_export(self):
        meta = self.make_run("retry", "exec\nlast command", status="done")
        args = mock.Mock(label="", events=5, expand=False, stream=False)
        trackers = {}

        def fail_log(path):
            if path == meta["log_file"]:
                raise OSError(errno.EAGAIN, "try again")
            return original_open(path)

        original_open = watch.open_regular_readonly
        with mock.patch.object(watch, "open_regular_readonly", side_effect=fail_log):
            watch.load_runs(self.live, time.time(), trackers, set(), watch.DEFAULT_VIBES, args)
        self.assertFalse(trackers["retry"].announced_end)
        self.assertFalse(self.reports.exists())
        watch.load_runs(self.live, time.time(), trackers, set(), watch.DEFAULT_VIBES, args)
        self.assertTrue(trackers["retry"].announced_end)
        self.assertIn("last command", Path(trackers["retry"].report_path).read_text(encoding="utf-8"))

    def test_retryable_receipt_open_defers_report_until_next_poll(self):
        original_open = watch.open_regular_readonly
        args = mock.Mock(label="", events=5, expand=False, stream=False)
        for name in ("EAGAIN", "EWOULDBLOCK", "EINTR"):
            with self.subTest(error=name):
                receipt = self.temp / f"{name}-receipt.json"
                receipt.write_text('{"summary":"complete receipt","checks":["verification passed"]}',
                                   encoding="utf-8")
                meta = self.make_run(name, "exec\nlast command\n", status="done",
                                     result_file=str(receipt), summary="incomplete fallback")
                trackers = {}
                since = time.time()
                report = self.reports / f"{name}-{name}.md"

                def fail_receipt(path):
                    if path == meta["result_file"]:
                        raise OSError(getattr(errno, name), "try again")
                    return original_open(path)

                with mock.patch.object(watch, "open_regular_readonly", side_effect=fail_receipt):
                    watch.load_runs(self.live, since, trackers, set(), watch.DEFAULT_VIBES, args)
                self.assertFalse(report.exists())
                self.assertEqual(trackers[name].report_path, "")
                self.assertFalse(list(self.reports.glob("*.tmp")))

                watch.load_runs(self.live, since, trackers, set(), watch.DEFAULT_VIBES, args)
                content = report.read_text(encoding="utf-8")
                self.assertIn("complete receipt", content)
                self.assertIn("verification passed", content)
                self.assertNotIn("incomplete fallback", content)

    def test_archive_preserves_observed_timestamps_beyond_live_event_limit(self):
        meta = self.make_run("times", "".join(f"exec\ncommand-{index:03d}\n" for index in range(205)))
        tracker = watch.RunTracker(meta)
        with mock.patch.object(watch, "now_str", return_value="01:02:03"):
            self.assertTrue(tracker.poll_log())
        self.assertEqual(len(tracker.events), 200)
        self.assertNotIn("command-000", [event[2] for event in tracker.events])

        log_file = Path(meta["log_file"])
        with log_file.open("ab") as output:
            output.write(b"exec\ncommand-000\n")
        with mock.patch.object(watch, "now_str", return_value="01:02:04"):
            self.assertTrue(tracker.poll_log())
        with log_file.open("ab") as output:
            output.write(b"exec\nunseen tail")

        meta["status"] = "done"
        with mock.patch.object(watch, "now_str", return_value="02:00:00"):
            tracker.export_report(self.reports)
        lines = Path(tracker.report_path).read_text(encoding="utf-8").splitlines()
        events = [line for line in lines if watch.COMMAND_EVENT in line]
        self.assertEqual(len(events), 207)
        self.assertEqual(events[0], f"- `01:02:03` {watch.COMMAND_EVENT} command-000")
        self.assertEqual(events[204], f"- `01:02:03` {watch.COMMAND_EVENT} command-204")
        self.assertEqual(events[205], f"- `01:02:04` {watch.COMMAND_EVENT} command-000")
        self.assertEqual(events[206], f"- `02:00:00` {watch.COMMAND_EVENT} unseen tail")

    def test_wrap_width_prefers_words_and_preserves_cjk_and_combining_marks(self):
        self.assertEqual(watch.wrap_width("long words here", "", "│  ", 10),
                         ["long words", "│  here"])
        self.assertEqual(watch.wrap_width("汉字文本", "", "│  ", 5), ["汉字", "│  文", "│  本"])
        self.assertEqual(watch.wrap_width("e\u0301x", "", "", 1), ["e\u0301", "x"])
        self.assertEqual(watch.wrap_width("汉字文本", "", "", 5, max_lines=1), ["汉字…"])
        for seconds, duration in ((45, "45s"), (258, "4m18s"), (8100, "2h15m"), (3600, "1h")):
            with self.subTest(seconds=seconds):
                self.assertEqual(watch.format_duration(seconds), duration)

    def test_50_column_board_preserves_full_vibes_timing_steps_and_events(self):
        phrase = "正在后厨用小火慢慢核对关键细节，工蜂有条不紊地推进每一步！"
        doing = "逐一核对输入数据与处理结果，确保中文和 English labels 都清晰可读"
        done = "已核对所有关键细节，请主控按清单复核完整的测试与交付结果。"
        summary = "已保留所有原始输出并完成横向对照，终端中的长行会自然换行。"
        event = "verify " + "narrow terminal coverage " * 3 + "keeps the full message"
        now = int(time.time())
        todo_meta = self.make_run("todo", f"exec\n{event}\ncodex\n[TODO] ✓ 检查 | ◐ {doing} | ○ 交付\n",
                                  start_ts=now - 258)
        legacy_meta = self.make_run("legacy", "codex\n已核对状态。\n", status="done", duration_sec=8100,
                                    summary=summary)
        trackers = {meta["run_id"]: watch.RunTracker(meta) for meta in (todo_meta, legacy_meta)}
        for tracker in trackers.values():
            self.assertTrue(tracker.poll_log())
        vibes = dict(watch.DEFAULT_VIBES, cooking=[phrase], done=[done])
        args = mock.Mock(label="", events=5, use_color=True)
        ansi = re.compile(r"\x1b\[[0-9;]*m")

        with mock.patch.object(watch.time, "time", return_value=now):
            for expanded in (set(), {"todo", "legacy"}):
                frame, visible = watch.render_board(trackers, vibes, 0, args, expanded, False, True, (50, 40))
                self.assertEqual(visible, ["todo", "legacy"])
                plain = ansi.sub("", frame)
                for line in plain.splitlines():
                    self.assertLessEqual(sum(map(watch.char_width, line)), 50, line)
                self.assertNotIn("…", plain)
                self.assertNotIn("...", plain)
                self.assertIn("\n\n┌─ [2]", plain)
                self.assertIn("\n│    ", plain)
                # Strip the continuation gutters to compare content across wrapping boundaries.
                joined = re.sub(r"\s+", "", plain.replace("\n│    ", ""))
                for text in (phrase, done, summary, "4m18s", "2h15m", "1/3 步"):
                    self.assertIn(re.sub(r"\s+", "", text), joined)
                if expanded:
                    self.assertIn(re.sub(r"\s+", "", event), joined)
                    self.assertIn("└─ ▾ 按 [1] 收起详情 (1 条命令)", plain)
                else:
                    self.assertIn(re.sub(r"\s+", "", doing), joined)
                    self.assertIn("└─ ▸ 按 [1] 展开详情 (1 条命令)", plain)
                    self.assertIn("\x1b[32m✓\x1b[0m \x1b[90m检查", frame)
                    self.assertIn("\x1b[36;1m│  ◐", frame)
                    self.assertIn("\x1b[90m│  ○", frame)

    def test_full_width_board_at_141_and_52_columns(self):
        now = int(time.time())
        trackers = {}
        for index in range(12):
            run_id = f"work-{index:02d}"
            meta = self.make_run(run_id, "codex\n已核对测试结果。\n", status="done", end_ts=now - index,
                                 duration_sec=258, exit_code=0, tokens=123)
            tracker = watch.RunTracker(meta)
            tracker.poll_log(finished=True)
            trackers[run_id] = tracker
        args = mock.Mock(label="", events=5, use_color=False)
        metadata = "status=done · exit=0 · 4m18s · 123 tokens"
        for cols in (141, 52):
            with self.subTest(cols=cols):
                viewport = watch.BoardViewport()
                viewport.follow_top = False
                viewport.selected_id = "work-07"
                viewport.scroll_top = 6
                frame, visible = watch.render_board(trackers, watch.DEFAULT_VIBES, 0, args, set(), False,
                                                    True, (cols, 16), viewport)
                lines = frame.splitlines()
                self.assertIn("─" * cols, lines)
                self.assertIn("work-07", visible)
                self.assertLessEqual(len(lines), 16)
                self.assertTrue(all(sum(map(watch.char_width, line)) <= cols for line in lines))
                self.assertRegex(frame, r"↑ 还有 \d+ 张卡片")
                self.assertRegex(frame, r"↓ 还有 \d+ 张卡片")
                title = next(line for line in lines if "▶ 👏 work-07" in line)
                if cols == 141:
                    self.assertEqual(sum(map(watch.char_width, title)), cols)
                    self.assertTrue(title.endswith(metadata))
                else:
                    joined = " ".join(line[5:] if line.startswith("│    ") else line for line in lines)
                    self.assertIn(metadata, joined)

        frame, visible = watch.render_board(trackers, watch.DEFAULT_VIBES, 0, args, set(), False, False, None)
        self.assertEqual(len(visible), 12)
        self.assertIn("─" * 110, frame.splitlines())

    def test_viewport_follows_new_top_and_recovers_when_selection_disappears(self):
        now = int(time.time())
        trackers = {}
        for index in range(5):
            run_id = f"run-{index}"
            trackers[run_id] = watch.RunTracker(self.make_run(run_id, start_ts=now - index))
        args = mock.Mock(label="", events=5, use_color=False)
        viewport = watch.BoardViewport()

        def visible_cards():
            return watch.render_board(trackers, watch.DEFAULT_VIBES, 0, args, set(), False,
                                      True, (140, 9), viewport)[1]

        self.assertTrue(viewport.follow_top)
        self.assertEqual(visible_cards(), ["run-0"])
        trackers["new-run"] = watch.RunTracker(self.make_run("new-run", start_ts=now + 1))
        self.assertEqual(visible_cards(), ["new-run"])
        self.assertEqual(viewport.selected_id, "new-run")
        self.assertEqual(viewport.scroll_top, 0)

        viewport.move(1)
        viewport.follow_top = False
        self.assertEqual(visible_cards(), ["run-0"])
        self.assertEqual(viewport.scroll_top, 1)
        del trackers["run-0"]
        self.assertEqual(visible_cards(), ["new-run"])
        self.assertEqual(viewport.selected_id, "new-run")
        self.assertEqual(viewport.scroll_top, 0)
        self.assertTrue(viewport.follow_top)

    def test_legacy_stage_markers_track_outcomes_and_keep_latest_three(self):
        log = "codex\nOld note\n\nFirst visible\n\nSecond visible\n\nLatest note\n"
        for status in ("running", "done", "ask", "partial", "timeout", "violation", "failed"):
            with self.subTest(status=status):
                tracker = watch.RunTracker(self.make_run("legacy", log, status=status))
                self.assertTrue(tracker.poll_log())
                args = mock.Mock(label="", events=5, use_color=True)
                frame, _ = watch.render_board({"legacy": tracker}, watch.DEFAULT_VIBES, 0, args,
                                              set(), False, False, None)
                self.assertNotIn("Old note", frame)
                self.assertIn("\x1b[32m✓\x1b[0m \x1b[90mFirst visible", frame)
                self.assertIn("\x1b[32m✓\x1b[0m \x1b[90mSecond visible", frame)
                if status == "running":
                    self.assertIn("\x1b[36;1m│  ◐ Latest note", frame)
                elif status == "done":
                    self.assertIn("\x1b[32m✓\x1b[0m \x1b[90mLatest note", frame)
                else:
                    expected_color = "33;1" if status in ("ask", "partial") else "31;1"
                    self.assertIn(f"\x1b[{expected_color}m│  ? Latest note", frame)


class Terminal:
    CLEAR = b"\x1b[H\x1b[J"
    CURSOR_HIDE = b"\x1b[?25l"
    CURSOR_SHOW = b"\x1b[?25h"
    ALT_ENTER = b"\x1b[?1049h"
    ALT_LEAVE = b"\x1b[?1049l"

    def __init__(self, test, *args, rows=70, cols=140):
        self.test = test
        self.master, self.slave = pty.openpty()
        test.addCleanup(os.close, self.master)
        test.addCleanup(os.close, self.slave)
        self.original = termios.tcgetattr(self.slave)
        self.resize(rows, cols)
        env = {key: value for key, value in test.env.items() if key not in ("LINES", "COLUMNS")}
        self.process = subprocess.Popen(test.command("--no-color", *args), env=env,
                                        stdin=self.slave, stdout=self.slave, stderr=self.slave)
        test.addCleanup(test.close_process, self.process)
        self.frame = b""
        self.output = bytearray()

    def send(self, key):
        os.write(self.master, key)

    def resize(self, rows, cols=140):
        fcntl.ioctl(self.slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        if hasattr(self, "process"):
            self.process.send_signal(signal.SIGWINCH)

    def read(self):
        chunk = os.read(self.master, 65536)
        self.output.extend(chunk)
        return chunk

    def wait_frame(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not select.select([self.master], [], [], max(0, deadline - time.monotonic()))[0]:
                break
            self.frame = (self.frame + self.read()).split(self.CLEAR)[-1]
            snapshot = self.frame.decode("utf-8", errors="replace")
            if predicate(snapshot):
                return snapshot
        self.test.fail(f"expected PTY frame not received: {self.frame.decode('utf-8', errors='replace')}")

    def assert_cbreak(self):
        self.test.assertFalse(termios.tcgetattr(self.slave)[3] & (termios.ICANON | termios.ECHO))
        self.test.assertTrue(self.output.startswith(self.ALT_ENTER + self.CURSOR_HIDE))
        self.test.assertNotIn(self.CURSOR_SHOW, self.output)

    def wait_exit(self):
        # TCSAFLUSH waits for pending output, so read it as a terminal would.
        deadline = time.monotonic() + 5
        while self.process.poll() is None and time.monotonic() < deadline:
            if select.select([self.master], [], [], 0.05)[0]:
                self.read()
        self.test.assertEqual(self.process.poll(), 0)
        while select.select([self.master], [], [], 0)[0]:
            self.read()

    def assert_restored(self):
        self.wait_exit()
        self.test.assertTrue(self.output.startswith(self.ALT_ENTER + self.CURSOR_HIDE))
        self.test.assertTrue(self.output.endswith(self.CURSOR_SHOW + self.ALT_LEAVE))
        self.test.assertEqual(termios.tcgetattr(self.slave), self.original)


class WatchTerminalTests(WatchFixture):
    def test_pty_follows_new_top_until_browsing_and_resumes_at_top(self):
        now = int(time.time())
        self.make_run("alpha", start_ts=now)
        for index in range(1, 6):
            self.make_run(f"older-{index}", start_ts=now - index)
        terminal = Terminal(self, rows=13)
        terminal.wait_frame(lambda frame: "┌─ [1] ▶ 🔥 alpha" in frame and "↓ 还有" in frame)

        self.make_run("beta", start_ts=now + 1)
        frame = terminal.wait_frame(lambda frame: "┌─ [1] ▶ 🔥 beta" in frame)
        self.assertNotIn("↑ 还有", frame)
        terminal.send(b"\x1b[B")
        terminal.wait_frame(lambda frame: "▶ 🔥 alpha" in frame)

        self.make_run("gamma", start_ts=now + 2)
        frame = terminal.wait_frame(lambda frame: "↑ 还有" in frame and "▶ 🔥 alpha" in frame)
        self.assertNotIn("🔥 gamma", frame)
        terminal.send(b"t")
        frame = terminal.wait_frame(lambda frame: "┌─ [1] ▶ 🔥 gamma" in frame)
        self.assertNotIn("↑ 还有", frame)
        self.make_run("delta", start_ts=now + 3)
        terminal.wait_frame(lambda frame: "┌─ [1] ▶ 🔥 delta" in frame)

        terminal.send(b"j")
        terminal.wait_frame(lambda frame: "▶ 🔥 gamma" in frame)
        terminal.send(b"\x1b[A")
        terminal.wait_frame(lambda frame: "┌─ [1] ▶ 🔥 delta" in frame)
        self.make_run("epsilon", start_ts=now + 4)
        terminal.wait_frame(lambda frame: "┌─ [1] ▶ 🔥 epsilon" in frame)
        terminal.send(b"q")
        terminal.assert_restored()

    def test_pty_toggles_empty_quick_failures(self):
        self.make_run("empty-bounce", status="failed", duration_sec=0)
        self.make_run("reported-failure", status="failed", duration_sec=1, summary="测试失败")
        terminal = Terminal(self)
        frame = terminal.wait_frame(lambda frame: "[e] 空错(1)" in frame and "💥 reported-failure" in frame)
        self.assertNotIn("empty-bounce", frame)

        terminal.send(b"e")
        frame = terminal.wait_frame(lambda frame: "💥 empty-bounce" in frame and "💥 reported-failure" in frame)
        self.assertIn("[e] 空错 ·", frame)

        terminal.send(b"e")
        frame = terminal.wait_frame(lambda frame: "[e] 空错(1)" in frame and "💥 reported-failure" in frame)
        self.assertNotIn("empty-bounce", frame)
        terminal.send(b"q")
        terminal.assert_restored()

    def test_pty_once_and_stream_keep_primary_screen(self):
        self.make_run("primary-screen", "exec\nrun tests\n")
        once = Terminal(self, "--once")
        once.wait_exit()
        self.assertIn("🔥 primary-screen".encode(), once.output)
        stream = Terminal(self, "--stream")
        stream.wait_frame(lambda frame: "run tests" in frame)
        stream.process.send_signal(signal.SIGTERM)
        stream.wait_exit()
        for terminal in (once, stream):
            self.assertNotIn(terminal.ALT_ENTER, terminal.output)
            self.assertNotIn(terminal.ALT_LEAVE, terminal.output)

    def test_pty_sigwinch_redraws_before_next_poll(self):
        self.make_run("resize")
        terminal = Terminal(self, rows=14, cols=52)
        terminal.wait_frame(lambda frame: "─" * 52 in frame.splitlines() and "按 [1] 展开" in frame)
        start = time.monotonic()
        terminal.resize(18, 141)
        terminal.wait_frame(lambda frame: "─" * 141 in frame.splitlines() and "按 [1] 展开" in frame, timeout=0.29)
        self.assertLess(time.monotonic() - start, 0.3)
        terminal.send(b"q")
        terminal.assert_restored()

    def test_pty_arrows_scroll_past_ten_and_toggle_focused_visible_slots(self):
        now = int(time.time())
        for index in range(1, 13):
            name = f"job-{index:02d}"
            self.make_run(name, f"exec\n{name} detail\n", status="done", end_ts=now - index,
                          summary=f"summary {name}")
        terminal = Terminal(self, rows=15, cols=141)
        terminal.wait_frame(lambda frame: "▶ 👏 job-01" in frame and "↓ 还有" in frame)

        def split_arrow(prefix, letter):
            terminal.send(b"\x1b")
            time.sleep(0.005)
            terminal.send(prefix)
            time.sleep(0.005)
            terminal.send(letter)

        split_arrow(b"[", b"B")
        terminal.wait_frame(lambda frame: "▶ 👏 job-02" in frame)
        terminal.send(b"\x1bj")  # Bare escape must not swallow a non-sequence key.
        terminal.wait_frame(lambda frame: "▶ 👏 job-03" in frame)
        for index in range(4, 11):
            terminal.send(b"j")
            terminal.wait_frame(lambda frame: f"▶ 👏 job-{index:02d}" in frame)
        split_arrow(b"O", b"B")
        frame = terminal.wait_frame(lambda frame: "▶ 👏 job-11" in frame and "↓ 还有 1 张卡片" in frame)
        self.assertIn("↑ 还有", frame)
        split_arrow(b"[", b"A")
        terminal.wait_frame(lambda frame: "▶ 👏 job-10" in frame)
        split_arrow(b"[", b"B")
        terminal.wait_frame(lambda frame: "▶ 👏 job-11" in frame)

        terminal.send(b"\r")
        terminal.wait_frame(lambda frame: "▶ 👏 job-11" in frame and "job-11 detail" in frame)
        terminal.send(b" ")
        frame = terminal.wait_frame(lambda frame: "▶ 👏 job-11" in frame and "按 [2] 展开" in frame
                                    and "job-11 detail" not in frame and "👏 job-12" in frame)
        slot = re.search(r"┌─ \[([1-9])\] 👏 job-12", frame)[1]
        terminal.send(b"9" + slot.encode())
        frame = terminal.wait_frame(lambda frame: "▶ 👏 job-12" in frame and "job-12 detail" in frame)
        self.assertNotIn("job-09 detail", frame)
        split_arrow(b"O", b"A")
        terminal.wait_frame(lambda frame: "▶ 👏 job-11" in frame)
        terminal.send(b"q")
        terminal.assert_restored()

    def test_pty_narrow_wrapped_cards_bind_only_visible_slots(self):
        now = int(time.time())
        log = "codex\n[TODO] ◐ 核对每一项输入输出并完整保留中文步骤用于对照测试结果和进度说明\n"
        self.make_run("visible", log, start_ts=now)
        self.make_run("offscreen", log, start_ts=now - 1)
        terminal = Terminal(self, rows=11, cols=50)
        frame = terminal.wait_frame(lambda frame: "按 [1] 展开" in frame)
        self.assertNotIn("┌─ [2]", frame)
        self.assertLessEqual(len(frame.splitlines()), 11)
        self.assertIn("│    ", frame)

        terminal.send(b"21")
        terminal.wait_frame(lambda frame: "按 [1] 收起" in frame)
        terminal.resize(24, 50)
        frame = terminal.wait_frame(lambda frame: "按 [2] 展开" in frame)
        self.assertIn("按 [1] 收起", frame)
        terminal.send(b"q")
        terminal.assert_restored()

    def test_pty_collapse_all_clears_offscreen_cards(self):
        now = int(time.time())
        self.make_run("visible", "exec\nvisible detail\n", start_ts=now)
        self.make_run("offscreen", "exec\noffscreen detail\n", start_ts=now - 1)
        terminal = Terminal(self, "--expand")
        terminal.wait_frame(lambda frame: "按 [1] 收起" in frame and "按 [2] 收起" in frame)
        terminal.resize(8)
        terminal.wait_frame(lambda frame: "按 [1] 收起" in frame and "┌─ [2]" not in frame)
        terminal.send(b"a")
        terminal.wait_frame(lambda frame: "按 [1] 展开" in frame)
        terminal.resize(70)
        frame = terminal.wait_frame(lambda frame: "按 [2] 展开" in frame)
        self.assertNotIn("offscreen detail", frame)
        terminal.send(b"q")
        terminal.assert_restored()

    def test_pty_slots_reorder_and_a_c_q(self):
        now = int(time.time())
        self.make_run("alpha", "exec\nalpha detail\n", start_ts=now)
        beta = self.make_run("beta", "exec\nbeta detail\n", start_ts=now - 1)
        for index in range(6):
            self.make_run(f"extra-{index}", f"exec\nextra detail {index}\n", start_ts=now - index - 2)
        self.make_run("finished", "exec\nfinished detail\n", status="done", summary="finished summary")
        terminal = Terminal(self)
        terminal.wait_frame(lambda frame: "┌─ [1] ▶ 🔥 alpha" in frame and "按 [9] 展开" in frame)
        terminal.assert_cbreak()

        terminal.resize(8)
        terminal.wait_frame(lambda frame: "按 [1] 展开" in frame and "┌─ [2]" not in frame)
        terminal.send(b"21")
        terminal.wait_frame(lambda frame: "alpha detail" in frame and "按 [1] 收起" in frame)
        terminal.resize(70)
        frame = terminal.wait_frame(lambda frame: "按 [9] 展开" in frame and "按 [2] 展开" in frame)
        self.assertNotIn("beta detail", frame)
        self.write_meta(dict(beta, start_ts=now + 1))
        terminal.wait_frame(lambda frame: "┌─ [1] ▶ 🔥 beta" in frame and "按 [2] 收起" in frame)

        terminal.send(b"1")
        terminal.wait_frame(lambda frame: "beta detail" in frame and "alpha detail" in frame)
        terminal.send(b"2")
        frame = terminal.wait_frame(lambda frame: "┌─ [2] ▶ 🔥 alpha" in frame
                                    and "按 [2] 展开" in frame and "按 [9] 展开" in frame)
        self.assertNotIn("alpha detail", frame)
        self.assertIn("beta detail", frame)

        terminal.send(b"9")
        terminal.wait_frame(lambda frame: "finished detail" in frame and "按 [9] 收起" in frame)
        terminal.send(b"a")
        frame = terminal.wait_frame(lambda frame: frame.count("收起详情") == 9)
        self.assertIn("extra detail 5", frame)
        terminal.send(b"a")
        frame = terminal.wait_frame(lambda frame: frame.count("展开详情") == 9)
        self.assertNotIn("beta detail", frame)
        self.assertIn("finished summary", frame)

        terminal.send(b"c")
        frame = terminal.wait_frame(lambda frame: "┌─ [8]" in frame and "┌─ [9]" not in frame and "按 [8]" in frame)
        self.assertNotIn("finished summary", frame)
        terminal.send(b"c")
        terminal.wait_frame(lambda frame: "按 [9] 展开" in frame and "finished summary" in frame)
        terminal.send(b"q")
        terminal.assert_restored()

    def test_pty_restores_termios_on_signals(self):
        self.make_run("signal", "codex\n开始处理。\n")
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=sig):
                terminal = Terminal(self, "--expand")
                terminal.wait_frame(lambda frame: "按 [1] 收起" in frame)
                terminal.assert_cbreak()
                terminal.process.send_signal(sig)
                terminal.assert_restored()


    def test_short_model_strips_gpt_version_prefix(self):
        self.assertEqual(watch.short_model("gpt-6.2-sol", "high"), "sol/high")
        self.assertEqual(watch.short_model("gpt-6.3-astra", "high"), "astra/high")
        self.assertEqual(watch.short_model("gpt-6.2-astra", "xhigh"), "astra/xhigh")


if __name__ == "__main__":
    unittest.main()
