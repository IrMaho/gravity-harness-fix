#!/usr/bin/env python3
"""Regression tests for gravity-harness-fix guards, telemetry, installer, and auditor."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "plugin" / "hooks"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "plugin" / "skills" / "agile-swarm" / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "plugin" / "skills" / "context-guard" / "scripts"))

import guard_and_log  # noqa: E402
import install_harness  # noqa: E402
import audit_transcripts  # noqa: E402
import worktree_team  # noqa: E402
import context_cockpit  # noqa: E402


class GuardHookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.logs_dir = Path(self.tmp.name) / "logs"
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.base_payload = {
            "conversationId": "test-conv-1",
            "workspacePaths": ["C:/work/demo"],
            "stepIdx": 12,
            "modelName": "test-model",
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_polling_loop_blocked_after_rapid_repeat(self) -> None:
        payload = {
            **self.base_payload,
            "toolCall": {"name": "manage_task", "args": {"Action": "status", "TaskId": "t-1"}},
        }
        r1 = guard_and_log._handle_pre_tool(payload, self.logs_dir)
        self.assertEqual(r1["decision"], "allow")

        r2 = guard_and_log._handle_pre_tool(payload, self.logs_dir)
        self.assertEqual(r2["decision"], "deny")
        self.assertIn("polling", r2["reason"].lower())

        issues = (self.logs_dir / "session-issues.jsonl").read_text(encoding="utf-8")
        self.assertIn("polling_loop_blocked", issues)

    def test_multiline_inline_script_blocked_and_short_allowed(self) -> None:
        short_ok = {
            **self.base_payload,
            "toolCall": {"name": "run_command", "args": {"CommandLine": "python -c \"print(123)\""}},
        }
        self.assertEqual(guard_and_log._handle_pre_tool(short_ok, self.logs_dir)["decision"], "allow")

        bad_multiline = {
            **self.base_payload,
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "python -c \"\nimport sys\nimport json\nprint(1)\n\""},
            },
        }
        r_bad = guard_and_log._handle_pre_tool(bad_multiline, self.logs_dir)
        self.assertEqual(r_bad["decision"], "deny")
        self.assertIn("multiline inline script", r_bad["reason"].lower())

        bad_node = {
            **self.base_payload,
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "node -e \"\nconst x = 1;\nconst y = 2;\nconsole.log(x+y);\n\""},
            },
        }
        self.assertEqual(guard_and_log._handle_pre_tool(bad_node, self.logs_dir)["decision"], "deny")

    def test_unguarded_export_and_grep_false_positive_filter(self) -> None:
        grep_ok = {
            **self.base_payload,
            "toolCall": {"name": "run_command", "args": {"CommandLine": "rg -n db_export scripts/"}},
        }
        self.assertEqual(guard_and_log._handle_pre_tool(grep_ok, self.logs_dir)["decision"], "allow")

        unsafe_export = {
            **self.base_payload,
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "python -m app.tools.db_export --all"},
            },
        }
        self.assertEqual(guard_and_log._handle_pre_tool(unsafe_export, self.logs_dir)["decision"], "ask")

        safe_export = {
            **self.base_payload,
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "python -m app.tools.db_export --run-id batch-1"},
            },
        }
        self.assertEqual(guard_and_log._handle_pre_tool(safe_export, self.logs_dir)["decision"], "allow")

    def test_windows_posix_scripts_unittest_guard(self) -> None:
        payload = {
            **self.base_payload,
            "toolCall": {"name": "run_command", "args": {"CommandLine": "python -m unittest discover -s scripts -p test_*.py"}},
        }
        res = guard_and_log._handle_pre_tool(payload, self.logs_dir)
        if os.name == "nt":
            self.assertEqual(res["decision"], "deny")
        else:
            self.assertEqual(res["decision"], "allow")

        wsl_ok = {
            **self.base_payload,
            "toolCall": {"name": "run_command", "args": {"CommandLine": "wsl -e python3 -m unittest discover -s scripts"}},
        }
        self.assertEqual(guard_and_log._handle_pre_tool(wsl_ok, self.logs_dir)["decision"], "allow")

    def test_blind_edit_retry_blocked_until_read(self) -> None:
        edit_payload = {
            **self.base_payload,
            "toolCall": {"name": "edit_file", "args": {"Path": "C:/work/demo/app.py"}},
        }
        self.assertEqual(guard_and_log._handle_pre_tool(edit_payload, self.logs_dir)["decision"], "allow")

        # Record edit failure in PostToolUse
        guard_and_log._handle_post_tool({**edit_payload, "error": "target not found"}, self.logs_dir)

        # Immediate second edit without reading must be blocked
        r_block = guard_and_log._handle_pre_tool(edit_payload, self.logs_dir)
        self.assertEqual(r_block["decision"], "deny")

        # Reading clears block
        read_payload = {
            **self.base_payload,
            "toolCall": {"name": "read_file", "args": {"Path": "C:/work/demo/app.py", "StartLine": 1, "EndLine": 50}},
        }
        guard_and_log._handle_post_tool(read_payload, self.logs_dir)
        self.assertEqual(guard_and_log._handle_pre_tool(edit_payload, self.logs_dir)["decision"], "allow")

    def test_duplicate_identical_read_blocked_and_reset_on_edit(self) -> None:
        read_payload = {
            **self.base_payload,
            "toolCall": {"name": "read_file", "args": {"Path": "C:/work/demo/mod.py", "StartLine": 10, "EndLine": 90}},
        }
        self.assertEqual(guard_and_log._handle_pre_tool(read_payload, self.logs_dir)["decision"], "allow")
        guard_and_log._handle_post_tool(read_payload, self.logs_dir)

        r_dup = guard_and_log._handle_pre_tool(read_payload, self.logs_dir)
        self.assertEqual(r_dup["decision"], "deny")

        # Editing the file invalidates duplicate-read cache
        edit_payload = {
            **self.base_payload,
            "toolCall": {"name": "edit_file", "args": {"Path": "C:/work/demo/mod.py"}},
        }
        guard_and_log._handle_post_tool(edit_payload, self.logs_dir)
        self.assertEqual(guard_and_log._handle_pre_tool(read_payload, self.logs_dir)["decision"], "allow")

    def test_empty_rg_exit_1_not_logged_as_error(self) -> None:
        rg_post = {
            **self.base_payload,
            "toolCall": {"name": "run_command", "args": {"CommandLine": "rg -n missing_sym src/"}},
            "error": "exit status 1",
        }
        guard_and_log._handle_post_tool(rg_post, self.logs_dir)
        self.assertFalse((self.logs_dir / "session-issues.jsonl").exists())

    def test_stop_allows_reactive_wait_when_not_fully_idle(self) -> None:
        res = guard_and_log._handle_stop(
            {**self.base_payload, "terminationReason": "NO_TOOL_CALL", "fullyIdle": False},
            self.logs_dir,
        )
        self.assertEqual(res, {})

        res_err = guard_and_log._handle_stop(
            {**self.base_payload, "terminationReason": "ERROR", "error": "stream dropped"},
            self.logs_dir,
        )
        self.assertEqual(res_err, {})
        self.assertIn("session_stop_error", (self.logs_dir / "session-issues.jsonl").read_text(encoding="utf-8"))

    def test_session_start_injects_system_message(self) -> None:
        res = guard_and_log._handle_session_start(self.base_payload, self.logs_dir)
        steps = res.get("injectSteps", [])
        self.assertEqual(len(steps), 1)
        msg = steps[0]["systemMessage"]["systemMessage"]
        self.assertIn("gravity-harness-fix active", msg)

    def test_parallel_inherit_write_subagent_blocked_while_share_and_research_allowed(self) -> None:
        inherit_coder = {
            **self.base_payload,
            "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "self", "Role": "Coder 1", "Workspace": "inherit"}},
        }
        self.assertEqual(guard_and_log._handle_pre_tool(inherit_coder, self.logs_dir)["decision"], "allow")

        # 2nd concurrent write-capable subagent in inherit workspace must be denied immediately
        inherit_coder_2 = {
            **self.base_payload,
            "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "self", "Role": "Coder 2"}},
        }
        r_block = guard_and_log._handle_pre_tool(inherit_coder_2, self.logs_dir)
        self.assertEqual(r_block["decision"], "deny")
        self.assertIn("Workspace='share'", r_block["reason"])

        # Switching to Workspace='share' succeeds without burning extra quota from the denied call
        share_coder_2 = {
            **self.base_payload,
            "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "self", "Role": "Coder 2", "Workspace": "share"}},
        }
        self.assertEqual(guard_and_log._handle_pre_tool(share_coder_2, self.logs_dir)["decision"], "allow")

        # Read-only research subagents are allowed in inherit alongside writers (3rd allowed spawn)
        researcher = {
            **self.base_payload,
            "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "research", "Role": "Scanner", "Workspace": "inherit"}},
        }
        self.assertEqual(guard_and_log._handle_pre_tool(researcher, self.logs_dir)["decision"], "allow")

        # 4th concurrent subagent inside 120s triggers Plan B burst prompt ('ask')
        share_coder_4 = {
            **self.base_payload,
            "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "self", "Role": "Coder 4", "Workspace": "share"}},
        }
        self.assertEqual(guard_and_log._handle_pre_tool(share_coder_4, self.logs_dir)["decision"], "ask")


class InstallerAndAuditorTests(unittest.TestCase):
    def test_install_and_uninstall_isolated_temp_profile(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td) / ".gemini"
            (fake_home / "config").mkdir(parents=True, exist_ok=True)
            cfg_path = fake_home / "config" / "config.json"
            cfg_path.write_text(json.dumps({"userSettings": {"autoExecutionPolicy": "EAGER"}}), encoding="utf-8")

            # Run installer against isolated fake profile via subprocess
            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "install_harness.py"),
                    "--gemini-root",
                    str(fake_home),
                    "--only-explicit",
                    "--skip-wsl",
                    "--skip-env",
                    "--logs-dir",
                    str(Path(td) / "logs"),
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            plugin_dir = fake_home / "config" / "plugins" / "gravity-harness-fix"
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertTrue((plugin_dir / "plugin.json").exists())
            self.assertTrue((plugin_dir / "hooks.json").exists())
            self.assertTrue((plugin_dir / "rules" / "AGENTS.md").exists())
            self.assertTrue((plugin_dir / "skills" / "gravity-session-doctor" / "SKILL.md").exists())
            self.assertTrue((plugin_dir / "skills" / "agile-swarm" / "SKILL.md").exists())
            self.assertTrue((plugin_dir / "skills" / "agile-swarm" / "scripts" / "worktree_team.py").exists())
            updated_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(updated_cfg["userSettings"]["autoExecutionPolicy"], "EAGER")
            self.assertTrue(updated_cfg["plugins"]["gravity-harness-fix"]["enabled"])

            # Verify clean uninstall on isolated profile
            u_proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "install_harness.py"),
                    "--uninstall",
                    "--gemini-root",
                    str(fake_home),
                    "--only-explicit",
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(u_proc.returncode, 0, u_proc.stderr + u_proc.stdout)
            self.assertFalse(plugin_dir.exists())
            re_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(re_cfg["userSettings"]["autoExecutionPolicy"], "EAGER")
            self.assertNotIn("gravity-harness-fix", re_cfg["plugins"])

    def test_transcript_auditor_detects_patterns(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tf = Path(td) / "transcript.jsonl"
            lines = [
                {"step_index": 0, "created_at": "2026-11-11T10:00:00Z", "type": "USER_INPUT", "content": "<USER_REQUEST> fix bug </USER_REQUEST>"},
                {"step_index": 1, "created_at": "2026-11-11T10:00:05Z", "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "manage_task", "args": {"Action": "status", "TaskId": "t1"}}]},
                {"step_index": 2, "created_at": "2026-11-11T10:00:06Z", "type": "GENERIC", "content": "Command exited with code 1\nUnicodeEncodeError: cp1252"},
                {"step_index": 3, "created_at": "2026-11-11T10:01:00Z", "type": "ERROR_MESSAGE", "content": "stream error"},
                {"step_index": 4, "created_at": "2026-11-11T10:02:00Z", "type": "PLANNER_RESPONSE", "tool_calls": []},
                {"step_index": 5, "created_at": "2026-11-11T10:02:15Z", "type": "USER_INPUT", "content": "چرا متوقف شدی ادامه بده"},
            ]
            tf.write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")
            rep = audit_transcripts.analyze_transcript("conv-demo", td, tf)
            self.assertEqual(rep["kind"], "user_chat")
            self.assertEqual(rep["manage_task_polls"], 1)
            self.assertEqual(rep["cmd_exit_nonzero"], 1)
            self.assertEqual(rep["cmd_error_types"].get("encoding_cp1252"), 1)
            self.assertEqual(rep["premature_stop_prompts"], 1)
            self.assertEqual(rep["api_error_steps"], 1)

    def test_worktree_team_create_list_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "demo-repo"
            repo.mkdir()
            for cmd in (
                ["git", "init", "-b", "main"],
                ["git", "config", "user.name", "Test User"],
                ["git", "config", "user.email", "test@example.com"],
            ):
                subprocess.run(cmd, cwd=repo, check=True, capture_output=True)
            (repo / "README.md").write_text("# demo\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

            created = worktree_team.create_worktrees(str(repo), ["slice-a", "slice-b"])
            self.assertEqual([c["status"] for c in created], ["created", "created"])
            wt_a = Path(created[0]["path"])
            wt_b = Path(created[1]["path"])
            self.assertTrue((wt_a / "README.md").exists())
            self.assertTrue((wt_b / "README.md").exists())

            listed = worktree_team.parse_worktree_porcelain(repo)
            self.assertEqual(len(listed), 3)

            # Dirty worktree must be skipped safely without --force
            (wt_a / "dirty.txt").write_text("wip\n", encoding="utf-8")
            res1 = worktree_team.cleanup_worktrees(str(repo), delete_branches=True)
            statuses1 = {Path(r["path"]).name: r["status"] for r in res1}
            self.assertEqual(statuses1["demo-repo-wt-slice-a"], "skipped_dirty")
            self.assertEqual(statuses1["demo-repo-wt-slice-b"], "removed+branch_deleted")

            # Forced cleanup removes dirty worktree and branch cleanly
            res2 = worktree_team.cleanup_worktrees(str(repo), force=True, delete_branches=True)
            self.assertEqual(len(res2), 1)
            self.assertEqual(res2[0]["status"], "removed+branch_deleted")
            self.assertFalse(wt_a.exists())

    def test_worktree_rescue_and_diff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "demo-repo"
            repo.mkdir()
            for cmd in (
                ["git", "init", "-b", "main"],
                ["git", "config", "user.name", "Test User"],
                ["git", "config", "user.email", "test@example.com"],
            ):
                subprocess.run(cmd, cwd=repo, check=True, capture_output=True)
            (repo / "README.md").write_text("# demo\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

            worktree_team.create_worktrees(str(repo), ["worker-engine"])
            wt_path = Path(td) / "demo-repo-wt-worker-engine"
            self.assertTrue(wt_path.exists())

            # Simulate interrupted subagent leaving code behind without committing
            (wt_path / "lib").mkdir(parents=True, exist_ok=True)
            (wt_path / "lib" / "engine.dart").write_text("class Engine {}\n", encoding="utf-8")

            # Rescue detects and commits footprint cleanly
            rescued = worktree_team.rescue_worktrees(str(repo))
            self.assertEqual(len(rescued), 1)
            self.assertEqual(rescued[0]["status"], "rescued_and_committed")
            self.assertIn("lib/engine.dart", [f.replace("\\", "/") for f in rescued[0]["rescued_files"]])

            # Diff displays committed changes against base
            diffs = worktree_team.diff_worktrees(str(repo), stat_only=True)
            self.assertEqual(len(diffs), 1)
            self.assertIn("lib/engine.dart", diffs[0]["diff"].replace("\\", "/"))

            # Cleanup
            worktree_team.cleanup_worktrees(str(repo), force=True, delete_branches=True)

    def test_context_cockpit_and_80_percent_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            brain = Path(td) / "brain" / "conv-test-cockpit" / ".system_generated" / "logs"
            brain.mkdir(parents=True, exist_ok=True)
            tf = brain / "transcript.jsonl"

            # Case 1: Healthy context (40k tokens / 200k = 20%)
            steps_healthy = [
                {"step_index": 0, "type": "USER_INPUT", "content": "hi"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 35000, "output_tokens": 5000},
            ]
            tf.write_text("\n".join(json.dumps(s) for s in steps_healthy), encoding="utf-8")
            rep1 = context_cockpit.analyze_conversation_context(conv_id="conv-test-cockpit", app_data_dir=Path(td), max_tokens=200000)
            self.assertEqual(rep1["status"], "HEALTHY")
            self.assertEqual(rep1["usage_pct"], 20.0)

            # Case 2: Critical context exceeding 80% (165k tokens / 200k = 82.5%)
            steps_critical = [
                *steps_healthy,
                {"step_index": 2, "type": "CHECKPOINT"},
                {"step_index": 3, "type": "ERROR_MESSAGE", "error": "stream timeout"},
                {"step_index": 4, "type": "PLANNER_RESPONSE", "input_tokens": 160000, "output_tokens": 5000},
            ]
            tf.write_text("\n".join(json.dumps(s) for s in steps_critical), encoding="utf-8")
            rep2 = context_cockpit.analyze_conversation_context(conv_id="conv-test-cockpit", app_data_dir=Path(td), max_tokens=200000)
            self.assertEqual(rep2["status"], "CRITICAL_THROTTLE_REQUIRED")
            self.assertEqual(rep2["usage_pct"], 82.5)
            self.assertEqual(rep2["checkpoint_compactions"], 1)
            self.assertEqual(rep2["error_steps"], 1)

            # Case 3: HTML cockpit dashboard generation
            html_out = Path(td) / "COCKPIT.html"
            context_cockpit.generate_html_cockpit(rep2, html_out)
            self.assertTrue(html_out.exists())
            html_content = html_out.read_text(encoding="utf-8")
            self.assertIn("82.5%", html_content)
            self.assertIn("CRITICAL", html_content)
            self.assertIn("Task Context Isolation Matrix", html_content)

    def test_context_cockpit_includes_cache_read_tokens_and_skips_null_rows(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tf = Path(td) / "transcript.jsonl"
            rows = [
                {"step_index": 0, "type": "USER_INPUT", "content": "hi"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "input_tokens": 3000,
                    "cache_read_tokens": 105000,
                    "output_tokens": 1000,
                },
                {"step_index": 2, "type": "PLANNER_RESPONSE", "input_tokens": None, "cache_read_tokens": None},
            ]
            tf.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
            rep = context_cockpit.analyze_conversation_context(
                conv_id="conv-cache",
                transcript_path=tf,
                max_tokens=200000,
            )
            self.assertEqual(rep["current_tokens"], 109000)
            self.assertEqual(rep["cache_read_tokens"], 105000)
            self.assertEqual(rep["usage_pct"], 54.5)

    def test_pre_invocation_live_95k_140k_alerts_and_compact_reset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            logs_dir = Path(td) / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            tf = Path(td) / "transcript.jsonl"

            def _write_tokens(in_tok: int, cache_tok: int, out_tok: int) -> None:
                tf.write_text(
                    json.dumps({
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "input_tokens": in_tok,
                        "cache_read_tokens": cache_tok,
                        "output_tokens": out_tok,
                    }) + "\n",
                    encoding="utf-8",
                )

            base = {
                "conversationId": "conv-live-ctx",
                "workspacePaths": [td],
                "transcriptPath": str(tf),
                "modelName": "test-model",
            }

            # 1) Cross 95K at step 16 (not divisible by 25!)
            _write_tokens(3000, 94000, 500)
            post_res = guard_and_log._handle_post_tool(
                {**base, "stepIdx": 16, "toolCall": {"name": "read_file", "args": {"Path": "a.py", "StartLine": 1, "EndLine": 20}}},
                logs_dir,
            )
            self.assertEqual(post_res, {})

            pre1 = guard_and_log._handle_pre_invocation({**base, "initialNumSteps": 17}, logs_dir)
            msg1 = pre1["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("Context Guard 95K", msg1)
            self.assertIn("/compact", msg1)

            # 2) Next turn immediately has zero duplicate spam
            pre2 = guard_and_log._handle_pre_invocation({**base, "initialNumSteps": 18}, logs_dir)
            self.assertEqual(pre2, {})

            # 3) Cross 140K at step 31 (31 - 16 == 15 >= 15) -> RED ALERT
            _write_tokens(3500, 142000, 1000)
            pre3 = guard_and_log._handle_pre_invocation({**base, "initialNumSteps": 31}, logs_dir)
            msg3 = pre3["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("RED ALERT", msg3)
            self.assertIn("146,500", msg3)

            # 4) After /compact drops context < 75K, tier resets cleanly
            _write_tokens(2000, 30000, 500)
            pre4 = guard_and_log._handle_pre_invocation({**base, "initialNumSteps": 46}, logs_dir)
            self.assertEqual(pre4, {})

            # 5) Growing back above 95K triggers 95K alert again cleanly
            _write_tokens(3000, 95000, 500)
            pre5 = guard_and_log._handle_pre_invocation({**base, "initialNumSteps": 61}, logs_dir)
            msg5 = pre5["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("Context Guard 95K", msg5)

    def test_read_thrash_turbo_redirect_and_large_edit_target_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            logs_dir = Path(td) / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            base = {"conversationId": "conv-turbo", "workspacePaths": [td], "stepIdx": 5, "modelName": "test"}
            old_env = os.environ.get("GRAVITY_ASSUME_TURBO")
            os.environ["GRAVITY_ASSUME_TURBO"] = "1"
            try:
                for i, (s, e) in enumerate([(1, 40), (41, 80), (81, 120)], start=1):
                    p = {**base, "stepIdx": i, "toolCall": {"name": "read_file", "args": {"Path": "src/app.py", "StartLine": s, "EndLine": e}}}
                    self.assertEqual(guard_and_log._handle_pre_tool(p, logs_dir)["decision"], "allow")
                    guard_and_log._handle_post_tool(p, logs_dir)

                # 4th read_file on same file redirects deterministically to turbo MCP
                p4 = {**base, "stepIdx": 4, "toolCall": {"name": "read_file", "args": {"Path": "src/app.py", "StartLine": 121, "EndLine": 160}}}
                r4 = guard_and_log._handle_pre_tool(p4, logs_dir)
                self.assertEqual(r4["decision"], "deny")
                self.assertIn("turbo", r4["reason"].lower())

                # Oversized edit_file Target (>60 lines) is denied
                big_target = "\n".join(f"line_{idx} = {idx}" for idx in range(65))
                edit_big = {**base, "toolCall": {"name": "edit_file", "args": {"Path": "src/app.py", "Target": big_target, "Replacement": "x = 1"}}}
                r_big = guard_and_log._handle_pre_tool(edit_big, logs_dir)
                self.assertEqual(r_big["decision"], "deny")
                self.assertIn("l:hh", r_big["reason"].lower())

                # Normal <=60 line edit Target is allowed
                small_target = "\n".join(f"line_{idx} = {idx}" for idx in range(25))
                edit_ok = {**base, "toolCall": {"name": "edit_file", "args": {"Path": "src/app.py", "Target": small_target, "Replacement": "x = 1"}}}
                self.assertEqual(guard_and_log._handle_pre_tool(edit_ok, logs_dir)["decision"], "allow")

                # When turbo is unavailable, 4th read is NOT deadlocked
                os.environ["GRAVITY_ASSUME_TURBO"] = "0"
                self.assertEqual(guard_and_log._handle_pre_tool(p4, logs_dir)["decision"], "allow")
            finally:
                if old_env is None:
                    os.environ.pop("GRAVITY_ASSUME_TURBO", None)
                else:
                    os.environ["GRAVITY_ASSUME_TURBO"] = old_env

    def test_large_cmd_output_and_agents_md_cache_bust_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            logs_dir = Path(td) / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            brain_root = Path(td) / "brain" / "conv-cmd" / ".system_generated"
            (brain_root / "logs").mkdir(parents=True, exist_ok=True)
            (brain_root / "steps" / "22").mkdir(parents=True, exist_ok=True)
            tf = brain_root / "logs" / "transcript.jsonl"
            (brain_root / "steps" / "22" / "output.txt").write_text("X" * 12000, encoding="utf-8")

            # Transcript at 110K live tokens
            tf.write_text(
                json.dumps({"step_index": 20, "type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 105000, "output_tokens": 500}) + "\n",
                encoding="utf-8",
            )
            base = {"conversationId": "conv-cmd", "workspacePaths": [td], "transcriptPath": str(tf), "modelName": "test"}

            # 1) Large run_command (>8KB spillover file) queues live alert for PreInvocation
            guard_and_log._handle_post_tool(
                {**base, "stepIdx": 22, "toolCall": {"name": "run_command", "args": {"CommandLine": "git log -p"}}},
                logs_dir,
            )
            pre = guard_and_log._handle_pre_invocation({**base, "initialNumSteps": 23}, logs_dir)
            msg = pre["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("Large Command Output", msg)
            self.assertIn("turbo", msg.lower())

            # 2) Editing AGENTS.md above 80K triggers Prompt-Cache-Bust ask
            edit_agents = {**base, "stepIdx": 24, "toolCall": {"name": "edit_file", "args": {"Path": str(Path(td) / "AGENTS.md"), "Target": "a", "Replacement": "b"}}}
            r_ask = guard_and_log._handle_pre_tool(edit_agents, logs_dir)
            self.assertEqual(r_ask["decision"], "ask")
            self.assertIn("cache", r_ask["reason"].lower())

            # 3) Editing AGENTS.md below 80K is allowed directly
            tf.write_text(
                json.dumps({"step_index": 25, "type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 40000, "output_tokens": 500}) + "\n",
                encoding="utf-8",
            )
            base_low = {**base, "conversationId": "conv-low"}
            r_ok = guard_and_log._handle_pre_tool(
                {**base_low, "stepIdx": 5, "toolCall": {"name": "edit_file", "args": {"Path": str(Path(td) / "AGENTS.md"), "Target": "a", "Replacement": "b"}}},
                logs_dir,
            )
            self.assertEqual(r_ok["decision"], "allow")

    def test_discover_gemini_roots_protects_gravity_3(self) -> None:
        roots = install_harness.discover_gemini_roots()
        for r in roots:
            self.assertNotIn("gravity-3", str(r).lower())

    def test_floor_aware_context_guard_no_nagging_after_compact_and_sticky_floor_alternatives(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            logs_dir = Path(td) / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            tf = Path(td) / "transcript.jsonl"

            # Simulate /compact (CHECKPOINT) leaving a sticky 120K baseline + only 10 steps since compact
            rows = [
                {"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 200000, "cache_read_tokens": 0, "output_tokens": 500},
                {"step_index": 2, "type": "CHECKPOINT"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 115000, "output_tokens": 500},
                *[{"step_index": 4 + i, "type": "USER_INPUT", "content": "ok"} for i in range(8)],
                {"step_index": 12, "type": "PLANNER_RESPONSE", "input_tokens": 4000, "cache_read_tokens": 135000, "output_tokens": 500},
            ]
            tf.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            base = {"conversationId": "conv-sticky", "workspacePaths": [td], "transcriptPath": str(tf), "modelName": "test"}

            # 1) Just compacted (<25 steps & <45K growth): MUST emit ZERO alerts even though total is 139.5K!
            pre_quiet = guard_and_log._handle_pre_invocation({**base, "initialNumSteps": 20}, logs_dir)
            self.assertEqual(pre_quiet, {})

            # 2) Grow +65K above 120.5K sticky floor (>=25 steps since compact) -> suggests alternatives, NOT /compact spam
            rows.extend([{"step_index": 13 + i, "type": "USER_INPUT", "content": "work"} for i in range(20)])
            rows.append({"step_index": 34, "type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 180000, "output_tokens": 500})
            tf.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            pre_alt = guard_and_log._handle_pre_invocation({**base, "initialNumSteps": 40}, logs_dir)
            msg = pre_alt["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("High Baseline", msg)
            self.assertIn("Do NOT ask the user to run /compact", msg)
            self.assertIn("fresh chat", msg.lower())

            # 3) Small extra growth (+10K) after alerting -> stays silent (needs +60K growth)
            rows.append({"step_index": 35, "type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 190000, "output_tokens": 500})
            tf.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            pre_silent = guard_and_log._handle_pre_invocation({**base, "initialNumSteps": 60}, logs_dir)
            self.assertEqual(pre_silent, {})

    def test_turbo_v2_shell_cat_block_and_sequential_read_nudge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            logs_dir = Path(td) / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            base = {"conversationId": "conv-tv2", "workspacePaths": [td], "stepIdx": 5, "modelName": "test"}
            old_env = os.environ.get("GRAVITY_ASSUME_TURBO")
            os.environ["GRAVITY_ASSUME_TURBO"] = "1"
            try:
                # Bare Get-Content / cat blocked -> turbo read
                r_cat = guard_and_log._handle_pre_tool(
                    {**base, "toolCall": {"name": "run_command", "args": {"CommandLine": "Get-Content src/app.py"}}},
                    logs_dir,
                )
                self.assertEqual(r_cat["decision"], "deny")
                self.assertIn("turbo", r_cat["reason"].lower())

                # Piped command stays allowed
                r_pipe = guard_and_log._handle_pre_tool(
                    {**base, "toolCall": {"name": "run_command", "args": {"CommandLine": "cat src/app.py | head -n 5"}}},
                    logs_dir,
                )
                self.assertEqual(r_pipe["decision"], "allow")

                # 4 sequential read_file calls across different files -> queues [Turbo v2 Tip]
                for i in range(1, 5):
                    guard_and_log._handle_post_tool(
                        {**base, "stepIdx": i, "toolCall": {"name": "read_file", "args": {"Path": f"f{i}.py", "StartLine": 1, "EndLine": 30}}},
                        logs_dir,
                    )
                pre = guard_and_log._handle_pre_invocation({**base, "initialNumSteps": 6}, logs_dir)
                msg = pre["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("Turbo v2 Tip", msg)
            finally:
                if old_env is None:
                    os.environ.pop("GRAVITY_ASSUME_TURBO", None)
                else:
                    os.environ["GRAVITY_ASSUME_TURBO"] = old_env


if __name__ == "__main__":
    unittest.main()
