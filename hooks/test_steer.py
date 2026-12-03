import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().with_name("steer.py")
RECEIPT = {"timed_out": False, "status": {"child": {"completed": "private receipt"}}}


class HookTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="gpt-with-taste-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "child state"
        self.audit = self.root / "audit.jsonl"

    def run_hook(self, event, *, bundled=False):
        raw = event if isinstance(event, str) else json.dumps(event)
        env = {**os.environ, "GPT_WITH_TASTE_HOOK_AUDIT": str(self.audit), "PLUGIN_DATA": str(self.state)}
        state_args = [] if bundled else ["--state-dir", str(self.state)]
        return subprocess.run(
            [sys.executable, str(SCRIPT), *state_args],
            input=raw, capture_output=True, encoding="utf-8", env=env, cwd=self.root, check=False,
        )

    def response(self, event):
        result = self.run_hook(event)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def assert_route(self, event, route):
        output = self.response(event)
        text = (SCRIPT.parent.parent / "prompts" / f"{route}-steer.md").read_text(encoding="utf-8").strip()
        self.assertEqual(output, {"continue": True, "hookSpecificOutput": {
            "hookEventName": event["hook_event_name"],
            "additionalContext": f"<gpt-with-taste-{route}-steer>\n{text}\n</gpt-with-taste-{route}-steer>",
        }})

    def test_child_identity_survives_startup_deduplication(self):
        submit = {"hook_event_name": "UserPromptSubmit", "prompt": "private prompt"}
        start = {"hook_event_name": "SubagentStart", "session_id": "main", "turn_id": "first"}
        self.assert_route({**submit, "session_id": "main"}, "user")
        for child in ("child/one", "child/two"):
            self.assert_route({**start, "agent_id": child}, "sub")
        self.assertEqual(self.response({**submit, "session_id": "child/one", "turn_id": "first"}), {"continue": True})
        self.assert_route({**submit, "session_id": "child/two", "turn_id": "second"}, "sub")
        self.assert_route({**submit, "session_id": "child/one", "turn_id": "second"}, "sub")
        wait = {"hook_event_name": "PostToolUse", "tool_name": "wait_agent", "tool_response": RECEIPT}
        self.assertEqual(self.response({**wait, "session_id": "child/one"}), {"continue": True})
        self.assert_route({**wait, "session_id": "main"}, "agent")

        audit = self.audit.read_text(encoding="utf-8")
        self.assertNotIn("private prompt", audit)
        self.assertNotIn("private receipt", audit)
        records = [json.loads(line) for line in audit.splitlines()]
        self.assertEqual(records[3]["reason"], "DEDUPLICATED")
        self.assertFalse(records[3]["emitted"])

    def test_bundled_start_loads_the_full_prompt_and_uses_plugin_state(self):
        result = self.run_hook({"hook_event_name": "SessionStart", "source": "startup"}, bundled=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        prompt = (SCRIPT.parent.parent / "prompts" / "main.md").read_text(encoding="utf-8").strip()
        self.assertEqual(context, f"<gpt-with-taste-main-steer>\n{prompt}\n</gpt-with-taste-main-steer>")

        start = {"hook_event_name": "SubagentStart", "session_id": "parent", "agent_id": "child", "turn_id": "first"}
        result = self.run_hook(start, bundled=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.state / "child-child.json").is_file())

    def test_supported_wait_aliases_and_mailbox_wake(self):
        wait = {"hook_event_name": "PostToolUse", "session_id": "main", "tool_response": json.dumps(RECEIPT)}
        for name in ("wait_agent", "multi_agent_v1.wait_agent", "multi_agent_v1wait_agent", "collaboration.wait_agent", "collaborationwait_agent"):
            with self.subTest(name=name):
                self.assert_route({**wait, "tool_name": name}, "agent")
        wake = {"timed_out": False, "message": "Wait completed."}
        self.assert_route({**wait, "tool_name": "collaborationwait_agent", "tool_response": wake}, "agent")
        last = json.loads(self.audit.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(last["reason"], "MAILBOX_UPDATE")

    def test_other_tools_and_incomplete_waits_are_ignored(self):
        wait = {"hook_event_name": "PostToolUse", "tool_name": "wait_agent", "tool_response": RECEIPT}
        for event in (
            {**wait, "tool_name": "mcp__server__wait_agent"},
            {**wait, "tool_name": "collaborationXwait_agent"},
            {**wait, "hook_event_name": "SubagentStop"},
            {**wait, "agent_id": "child"},
            {**wait, "tool_response": {**RECEIPT, "timed_out": True}},
            {**wait, "tool_response": {"timed_out": False, "status": {"child": "not_found"}}},
        ):
            with self.subTest(event=event):
                self.assertEqual(self.response(event), {"continue": True})

    def test_invalid_events_and_unusable_state_fail_visibly(self):
        for event, code in (
            ("", "INVALID_INPUT"),
            ("{", "INVALID_INPUT"),
            ({"hook_event_name": "SubagentStart", "session_id": "main"}, "MISSING_METADATA"),
            ({"hook_event_name": "PostToolUse", "tool_name": "wait_agent"}, "MISSING_METADATA"),
        ):
            with self.subTest(event=event):
                result = self.run_hook(event)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertIn(f"[{code}]", result.stderr)
        self.state.write_text("not a directory", encoding="utf-8")
        result = self.run_hook({"hook_event_name": "UserPromptSubmit", "session_id": "main"})
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("[STATE_IO_FAILED]", result.stderr)

    def test_audit_failure_leaves_context_available(self):
        self.audit = self.root
        result = self.run_hook({"hook_event_name": "UserPromptSubmit", "session_id": "main"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[AUDIT_WRITE_FAILED]", result.stderr)
        self.assertIn("hookSpecificOutput", json.loads(result.stdout))
