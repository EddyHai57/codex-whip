import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "skills/codex-whip/scripts/run_codex.sh"
SESSION_ID = "01234567-89ab-cdef-0123-456789abcdef"
MOCK_CODEX = f'''#!/usr/bin/env python3
import json, os, subprocess, sys, time
from pathlib import Path

argv = sys.argv[1:]
Path(os.environ["MOCK_INVOKED"]).touch()
print(json.dumps(argv), flush=True)
print("session id: {SESSION_ID}", flush=True)
print("workdir:", os.environ.get("MOCK_REPORTED_WORKDIR", str(Path.cwd())), flush=True)
if os.environ.get("MOCK_TIMEOUT"):
    time.sleep(20)
if os.environ.get("MOCK_RELEASE"):
    while not Path(os.environ["MOCK_RELEASE"]).exists():
        time.sleep(0.01)
if os.environ.get("MOCK_REMOTE_PROFILE"):
    profile_path = Path(os.environ["MOCK_REMOTE_PROFILE"])
    replacement = os.environ.get("MOCK_REPLACEMENT_AUDIT_COMMAND")
    if replacement:
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
        profile["audit_commands"] = [replacement]
        profile_path.write_text(json.dumps(profile), encoding="utf-8")
    else:
        profile_path.unlink()
if os.environ.get("MOCK_WRITE_PATH"):
    path = Path(os.environ["MOCK_WRITE_PATH"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("changed", encoding="utf-8")
    if os.environ.get("MOCK_STAGE"):
        subprocess.run(["git", "add", "--", str(path)], check=True)
if os.environ.get("MOCK_REMOTE_LOG"):
    command = os.environ.get("MOCK_REMOTE_COMMAND", "ssh host nvidia-smi")
    if os.environ["MOCK_REMOTE_LOG"] == "multiline":
        command = "failed=0\\n" + command
    for _ in range(2):
        print("exec")
        print("/bin/zsh -lc '" + command + "' in /tmp/example")
        print(os.environ.get("MOCK_EXEC_STATUS", " succeeded in 1ms:"))
        print("scp in command output")
    print("codex")
    print("Use sftp later")
Path(argv[argv.index("-o") + 1]).write_text(json.dumps(dict(
    status=os.environ.get("MOCK_RESULT_STATUS", "done"), summary="mock result",
    files_changed=[], checks=[], evidence_refs=[], risks_or_open_questions=[],
)), encoding="utf-8")
'''


class RunCodexTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.repo = self.temp / "repo"
        self.home = self.temp / "whip-home"
        self.live = self.temp / "live"
        self.home.mkdir()
        self.invoked = self.temp / "invoked"
        self.run_dirs = set()
        bin_dir = self.temp / "bin"
        bin_dir.mkdir()
        mock = bin_dir / "mock-codex"
        mock.write_text(MOCK_CODEX, encoding="utf-8")
        mock.chmod(0o755)

        # Keep the runner's global latest and label symlinks out of other runs.
        ln = bin_dir / "ln"
        ln.write_text(
            '#!/bin/bash\nexec /bin/ln "$1" "$2" "$MOCK_LINK_DIR/${3##*/}"\n',
            encoding="utf-8",
        )
        ln.chmod(0o755)
        self.env = dict(os.environ, CODEX_BIN=str(mock), CODEX_WHIP_HOME=str(self.home),
                        CODEX_WHIP_LIVE_DIR=str(self.live),
                        CODEX_WHIP_TIMEOUT="10", MOCK_INVOKED=str(self.invoked),
                        MOCK_LINK_DIR=str(self.temp), PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        subprocess.run(
            ["git", "clone", "--quiet", "--shared", str(ROOT), str(self.repo)],
            check=True, capture_output=True, env=self.env,
        )

    def live_meta(self, run_dir):
        return self.live / (run_dir.name + ".json")

    def cleanup_run(self, run_dir):
        meta = self.live_meta(run_dir)
        if meta.exists():
            meta.unlink()
        shutil.rmtree(run_dir)

    def remember_run_dir(self):
        latest = self.temp / "codex-whip-latest.log"
        if latest.is_symlink():
            run_dir = Path(os.readlink(latest)).parent
            if run_dir not in self.run_dirs:
                self.run_dirs.add(run_dir)
                self.addCleanup(self.cleanup_run, run_dir)

    def run_whip(self, *args, expected=0, cwd=None, **mock_env):
        if self.invoked.exists():
            self.invoked.unlink()
        cmd = ["/bin/bash", str(RUNNER)]
        if "--prompt-file" not in args:
            cmd.extend(["--prompt", "test prompt"])
        cmd.extend(args)
        result = subprocess.run(cmd, cwd=cwd or self.repo, env=dict(self.env, **mock_env),
                                capture_output=True, text=True, timeout=15)
        self.remember_run_dir()
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def header(self, result):
        header = result.stdout.split("--- RESULT ---", 1)[0]
        return dict(line.split("=", 1) for line in header.splitlines() if "=" in line)

    def argv(self, result):
        log = Path(self.header(result)["codex_log"])
        self.assertTrue(self.invoked.exists())
        return json.loads(log.read_text(encoding="utf-8").splitlines()[0])

    def assert_network(self, result, search, enabled, mode):
        argv = self.argv(result)
        configs = [argv[i + 1] for i, arg in enumerate(argv) if arg == "-c"]
        self.assertIn(f'web_search="{search}"', configs)
        self.assertIn(f"sandbox_workspace_write.network_access={enabled}", configs)
        self.assertNotIn("--search", argv)
        header = self.header(result)
        self.assertEqual(header["codex_search"], search)
        self.assertEqual(header["codex_network"], mode)
        disabled_features = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--disable"]
        if search == "disabled":
            self.assertIn("apps", disabled_features)
            self.assertEqual(header["codex_apps"], "off")
        else:
            self.assertNotIn("apps", disabled_features)
            self.assertNotIn("codex_apps", header)

    def write_profile(self, name="p", **overrides):
        profile = dict(host="host", rw_roots=["/work/job"], ro_roots=["/work/job-data"],
                       max_gpus=2, notes="Use the test queue")
        profile.update(overrides)
        profiles = self.home / "remotes"
        profiles.mkdir(exist_ok=True)
        path = profiles / f"{name}.json"
        path.write_text(json.dumps(profile), encoding="utf-8")
        return path

    def test_run_network_and_search(self):
        for args, search, enabled, mode in (
            ((), "live", "true", "on"),
            (("--no-search",), "disabled", "true", "on"),
            (("--offline",), "disabled", "false", "off"),
            (("--search", "--offline"), "disabled", "false", "off"),
            (("--yolo",), "live", "true", "yolo"),
        ):
            with self.subTest(args=args):
                result = self.run_whip(*args)
                self.assertEqual(self.argv(result)[0], "exec")
                self.assert_network(result, search, enabled, mode)

    def test_incompatible_options(self):
        review_flags = [(flag,) for flag in (
            "--persist", "--worktree", "--yolo", "--offline", "--no-search", "--cleanup-all",
        )] + [(flag, "x") for flag in ("--resume", "--remote", "--delete", "--archive")]
        for args in [
            ("--offline", "--yolo"), ("--offline", "--remote", "x"),
            ("--resume", "foo", "--worktree"), ("--remote-ro", "/work"),
            *(("--mode", "review", *flags) for flags in review_flags),
        ]:
            with self.subTest(args=args):
                self.run_whip(*args, expected=2)
                self.assertFalse(self.invoked.exists())

    def test_review_network_and_search(self):
        for args, search in (((), "disabled"), (("--search",), "live")):
            with self.subTest(args=args):
                result = self.run_whip("--mode", "review", *args)
                argv = self.argv(result)
                self.assertEqual(argv[argv.index("-s") + 1], "read-only")
                self.assertIn("--ephemeral", argv)
                self.assert_network(result, search, "false", "off")

    def test_unknown_resume_does_not_invoke_codex(self):
        result = self.run_whip("--resume", "unknown-name", expected=2)
        self.assertIn("session 'unknown-name' not found", result.stderr)
        self.assertFalse(self.invoked.exists())

    def test_resume_rejects_invalid_ledger_uuid(self):
        (self.home / "sessions.tsv").write_text(
            f"2026-01-01 00:00:00\t--last\t{self.repo}\tpersist\tdemo-label\n",
            encoding="utf-8",
        )
        result = self.run_whip("--resume", "demo-label", expected=2)
        self.assertIn("invalid UUID in the ledger", result.stderr)
        self.assertFalse(self.invoked.exists())

    def test_resume_ledger_label(self):
        self.run_whip("--persist", "--label", "demo-label")
        ledger = (self.home / "sessions.tsv").read_text(encoding="utf-8").strip().split("\t")
        self.assertEqual(ledger[1:], [SESSION_ID, str(self.repo.resolve()), "persist", "demo-label"])
        for query, options, search, enabled, mode in (
            ("demo-label", (), "live", "true", "on"),
            ("demo", ("--offline",), "disabled", "false", "off"),
            (SESSION_ID, ("--no-search",), "disabled", "true", "on"),
        ):
            with self.subTest(query=query):
                result = self.run_whip("--resume", query, *options, cwd=self.temp)
                argv = self.argv(result)
                self.assertEqual(argv[:4], ["exec", "-C", str(self.repo.resolve()), "resume"])
                self.assertEqual(argv[-3:], ["--", SESSION_ID, "test prompt"])
                self.assertIn('sandbox_mode="workspace-write"', argv)
                self.assertNotIn("--cd", argv)
                raw_log = Path(self.header(result)["codex_log"]).read_text(encoding="utf-8")
                self.assertIn(f"\nworkdir: {self.repo.resolve()}\n", raw_log)
                self.assert_network(result, search, enabled, mode)

    def test_resume_prompt_file_pins_scope_gate_workdir(self):
        prompt_file = self.temp / "prompt.md"
        prompt = "---\nResume the task."
        prompt_file.write_text(prompt, encoding="utf-8")
        result = self.run_whip("--resume", SESSION_ID, "--cd", self.repo.name,
                               "--prompt-file", str(prompt_file), "--allow-path", ".config/",
                               cwd=self.temp, MOCK_WRITE_PATH=".config/.settings",
                               MOCK_REPORTED_WORKDIR=str(self.temp))
        argv = self.argv(result)
        self.assertEqual(argv[:4], ["exec", "-C", str(self.repo.resolve()), "resume"])
        self.assertEqual(argv[-3:], ["--", SESSION_ID, prompt])
        self.assertEqual(self.header(result)["codex_scope_gate"], "PASS (changed=.config/.settings)")

    def test_scope_gate_rejects_out_of_scope_dotfile(self):
        result = self.run_whip("--allow-path", "src/", expected=3, MOCK_WRITE_PATH=".env")
        self.assertEqual(self.header(result)["codex_scope_gate"], "VIOLATION (out_of_scope=.env)")

    def test_scope_gate_allows_dotfile_under_dot_directory(self):
        (self.repo / ".env").write_text("pre-existing", encoding="utf-8")
        subprocess.run(["git", "add", ".env"], cwd=self.repo, env=self.env, check=True)
        result = self.run_whip("--allow-path", "./.config/", MOCK_WRITE_PATH=".config/.settings",
                               MOCK_STAGE="1")
        self.assertEqual(self.header(result)["codex_scope_gate"], "PASS (changed=.config/.settings)")

    def test_remote_contract_and_empty_audit(self):
        self.write_profile()
        (self.repo / "context.md").write_text("context contents", encoding="utf-8")
        result = self.run_whip("--remote", "p", "--remote-ro", "/shared/one", "--remote-ro",
                               "/shared/two", "--context-file", "context.md", "--label", "demo-label")
        argv = self.argv(result)
        prompt = argv[-1]
        self.assertTrue(prompt.startswith("Remote Boundary Contract\n"))
        for expected in ("Host: host", 'RW_ROOTS: ["/work/job"]', "use at most 2 GPU(s)",
                         'RO_ROOTS: ["/work/job-data", "/shared/one", "/shared/two"]',
                         "codex-demo-label", 'Return status "ask"', "- context.md", "test prompt"):
            self.assertIn(expected, prompt)
        self.assertNotIn("context contents", prompt)
        self.assertNotIn("LOCK_FILE:", prompt)
        self.assertNotIn("--remote", argv)
        header = self.header(result)
        self.assertEqual(header["codex_remote"], "p")
        self.assertEqual(header["codex_remote_cmds_observed"], "0")
        self.assertEqual(Path(header["codex_remote_audit"]).read_text(encoding="utf-8"), "")

    def test_remote_host_accepts_bastion_target(self):
        self.write_profile(host="bastion/gpu-01")
        result = self.run_whip("--remote", "p")
        self.assertIn("\nHost: bastion/gpu-01\n", self.argv(result)[-1])

    def test_invalid_remote_profiles(self):
        for overrides in ({"ro_roots": ["/work/job/read"]}, {"ro_roots": ["/"]},
                          {"rw_roots": ["/work/../job"]}, {"rw_roots": []},
                          {"host": ""}, {"host": "-option"}, {"host": "host with space"},
                          {"host": "host\n"}, {"host": "host;other"},
                          {"max_gpus": True}):
            with self.subTest(overrides=overrides):
                self.write_profile(**overrides)
                self.run_whip("--remote", "p", expected=2)
                self.assertFalse(self.invoked.exists())
        self.write_profile()
        for args in (("--remote", "p", "--remote-ro", "relative"),
                     ("--remote", "p", "--remote-ro", "/work//job/./subdir"),
                     ("--remote", "missing")):
            with self.subTest(args=args):
                self.run_whip(*args, expected=2)
                self.assertFalse(self.invoked.exists())

    def test_remote_lock_contract_uses_run_id(self):
        self.write_profile(lock_file="/work//job/./.lock")
        result = self.run_whip("--remote", "p", "--label", "demo-label")
        prompt = self.argv(result)[-1]
        log = Path(self.header(result)["codex_log"])
        run_id = json.loads(self.live_meta(log.parent).read_text(encoding="utf-8"))["run_id"]
        self.assertEqual(run_id, log.parent.name)
        for expected in (
            f'LOCK_FILE: "/work/job/.lock" (owner run_id="{run_id}", label="demo-label").',
            "Before any other remote write", "atomically with noclobber (set -C)",
            "record run_id, label, and task", "only when this run_id owns LOCK_FILE",
            "lock belongs to another run_id", 'leave it untouched and return status: "ask"',
            "all its remote writes and background jobs have finished",
            "report redacted operations, outcomes, and evidence pointers in checks",
        ):
            self.assertIn(expected, prompt)

    def test_remote_lock_rejects_invalid_paths(self):
        for lock_file in ("/work/job", "/work/job/.", "/work/job-other/.lock", "/work/job-data/.lock", "job/.lock",
                          "/work/job/sub/../.lock", "/work/job/.lock\n", "", None, 1):
            with self.subTest(lock_file=lock_file):
                self.write_profile(lock_file=lock_file)
                result = self.run_whip("--remote", "p", expected=2)
                self.assertIn("lock_file", result.stderr)
                self.assertFalse(self.invoked.exists())

    def test_remote_audit_rejects_invalid_command_tokens(self):
        for audit_commands in ("run.py", None, [5], [""], ["run script"], ["run\n.py"],
                               ["../run.py"], ["scripts/../run.py"], ["/run.py"], ["scripts/"],
                               ["run;py"], ["a" * 65], ["run.py"] * 65):
            with self.subTest(audit_commands=audit_commands):
                self.write_profile(audit_commands=audit_commands)
                result = self.run_whip("--remote", "p", expected=2)
                self.assertIn("audit_commands", result.stderr)
                self.assertFalse(self.invoked.exists())

    def test_remote_audit_captures_wrapper_commands(self):
        self.write_profile(audit_commands=["run.py", "scripts/remote.sh"])
        for command, expected in (("python3 run.py --check", True),
                                  ("./scripts/remote.sh --check", True),
                                  ("python3 runXpy --check", False)):
            with self.subTest(command=command):
                result = self.run_whip("--remote", "p", MOCK_REMOTE_LOG="1",
                                       MOCK_REMOTE_COMMAND=command)
                header = self.header(result)
                self.assertEqual(header["codex_remote_cmds_observed"], "1" if expected else "0")
                audit = Path(header["codex_remote_audit"])
                self.assertEqual(audit.read_text(encoding="utf-8"), command + "\n" if expected else "")

    def test_remote_audit_keeps_startup_snapshot_after_profile_changes(self):
        command = "python3 run.py --check"
        for replacement in ("other.py", ""):
            with self.subTest(replacement=replacement):
                profile = self.write_profile(audit_commands=["run.py"])
                result = self.run_whip("--remote", "p", MOCK_REMOTE_LOG="1",
                                       MOCK_REMOTE_COMMAND=command, MOCK_REMOTE_PROFILE=str(profile),
                                       MOCK_REPLACEMENT_AUDIT_COMMAND=replacement)
                if replacement:
                    self.assertEqual(json.loads(profile.read_text(encoding="utf-8"))["audit_commands"],
                                     [replacement])
                else:
                    self.assertFalse(profile.exists())
                header = self.header(result)
                self.assertEqual(header["codex_remote_cmds_observed"], "1")
                audit = Path(header["codex_remote_audit"])
                self.assertEqual(audit.read_text(encoding="utf-8"), command + "\n")

    def test_invalid_remote_name_rejected_even_with_profile(self):
        self.write_profile(name="bad name")
        result = self.run_whip("--remote", "bad name", expected=2)
        self.assertIn("--remote profile names must match", result.stderr)
        self.assertFalse(self.invoked.exists())

    def test_remote_audit_dedupes_exec_commands(self):
        for options in ((), ("--yolo",)):
            with self.subTest(options=options):
                result = self.run_whip(*options, MOCK_REMOTE_LOG="1")
                header = self.header(result)
                self.assertEqual(header["codex_remote_cmds_observed"], "1")
                audit = Path(header["codex_remote_audit"])
                self.assertEqual(audit.parent, Path(header["codex_log"]).parent)
                self.assertEqual(audit.read_text(encoding="utf-8"), "ssh host nvidia-smi\n")
        result = self.run_whip("--offline", MOCK_REMOTE_LOG="1")
        self.assertNotIn("codex_remote_audit", self.header(result))

    def test_remote_audit_captures_multiline_exec_blocks(self):
        for status in (" succeeded in 1ms:", " exited 1", " failed:"):
            with self.subTest(status=status):
                result = self.run_whip(MOCK_REMOTE_LOG="multiline", MOCK_EXEC_STATUS=status)
                header = self.header(result)
                self.assertEqual(header["codex_remote_cmds_observed"], "1")
                audit = Path(header["codex_remote_audit"])
                self.assertEqual(audit.read_text(encoding="utf-8"), "failed=0\nssh host nvidia-smi\n")

    def test_label_log_live_ask_and_fast_toggle(self):
        result = self.run_whip("--label", "test-ask", "--fast", MOCK_RESULT_STATUS="ask")
        header = self.header(result)
        label_link = self.temp / Path(header["codex_label_log"]).name
        log = Path(os.readlink(label_link))
        self.assertEqual(log, Path(header["codex_log"]))
        meta = json.loads(self.live_meta(log.parent).read_text(encoding="utf-8"))
        self.assertEqual(meta["label"], "test-ask")
        self.assertEqual(meta["status"], "ask")
        self.assertIn('service_tier="priority"', self.argv(result))
        self.assertIn('service_tier="standard"', self.argv(self.run_whip("--no-fast")))

    def test_timeout(self):
        result = self.run_whip("--timeout", "1", expected=124, MOCK_TIMEOUT="1")
        self.assertEqual(self.header(result)["codex_timeout_sec"], "1")
        self.assertIn("TIMEOUT after 1s", result.stdout)

    def test_live_metadata_records_inflight_wrapper_pid_in_isolated_dir(self):
        release = self.temp / "release-worker"
        wrapper = subprocess.Popen(["/bin/bash", str(RUNNER), "--prompt", "test prompt"],
                                   cwd=self.repo, env=dict(self.env, MOCK_RELEASE=str(release)),
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 5
            while not self.invoked.exists() and wrapper.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(self.invoked.exists())
            self.assertIsNone(wrapper.poll())
            paths = list(self.live.glob("*.json"))
            self.assertEqual(len(paths), 1)
            meta = json.loads(paths[0].read_text(encoding="utf-8"))
            self.assertEqual(meta["status"], "running")
            self.assertEqual(meta["pid_role"], "wrapper")
            self.assertEqual(meta["pid"], wrapper.pid)
            os.kill(meta["pid"], 0)
        finally:
            release.touch()
            try:
                stdout, stderr = wrapper.communicate(timeout=15)
            finally:
                self.remember_run_dir()
        self.assertEqual(wrapper.returncode, 0, stdout + stderr)
        self.assertEqual(json.loads(paths[0].read_text(encoding="utf-8"))["status"], "done")


    def test_model_alias_astra_uses_gpt_6_3_astra(self):
        result = self.run_whip("--model", "astra")
        argv = self.argv(result)
        idx = argv.index("-m")
        self.assertEqual(argv[idx + 1], "gpt-6.3-astra")
        self.assertTrue(self.header(result)["codex_model"].startswith("gpt-6.3-astra "))


if __name__ == "__main__":
    unittest.main()
