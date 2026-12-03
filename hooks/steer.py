"""Return the instructions for a Codex hook event supplied as JSON on stdin."""

import argparse
import json
import os
import re
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from urllib.parse import quote


PROMPTS = Path(__file__).resolve().parents[1] / "prompts"
WAIT_TOOL = re.compile(r"^(?:(?:multi_agent_v1|collaboration)\.?)?wait_agent$")


class HookError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def required_string(event, key):
    value = event.get(key)
    if not isinstance(value, str) or not value:
        raise HookError("MISSING_METADATA", f"{key} must be a nonempty string")
    return value


def wait_outcome(response):
    # 不同版本的 Codex 可能传入 JSON 对象或 JSON 字符串
    if isinstance(response, str):
        try:
            response = json.loads(response)
        except json.JSONDecodeError:
            return None

    if not isinstance(response, dict) or response.get("timed_out") is not False:
        return None

    status = response.get("status")
    if isinstance(status, dict) and any(
        isinstance(item, dict) and isinstance(item.get("completed"), str)
        for item in status.values()
    ):
        return "INJECTED"
    # 邮箱唤醒只表示有消息待处理
    if "status" not in response and response.get("message") == "Wait completed.":
        return "MAILBOX_UPDATE"
    return None


def child_file(state_dir, child_id):
    # 编码子代理 ID 以便将它用作单个文件名
    return state_dir / f"child-{quote(child_id, safe='')}.json"


def pending_turn(file):
    try:
        turn = json.loads(file.read_text(encoding="utf-8"))
        if turn is not None and (not isinstance(turn, str) or not turn):
            raise ValueError("Expected a turn ID or null")
        return True, turn
    except FileNotFoundError:
        # Windows 在父路径是普通文件时也可能报告找不到文件
        if not file.parent.exists() or file.parent.is_dir():
            return False, None
        raise HookError("STATE_IO_FAILED", f"Expected a directory at {file.parent}")
    except (OSError, ValueError) as error:
        raise HookError("STATE_IO_FAILED", f"Cannot read {file}: {error}") from error


def save_child(file, turn):
    staged = None
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        # 先写入临时文件再替换记录 避免其他 Hook 读到一半的内容
        with tempfile.NamedTemporaryFile(dir=file.parent, delete=False) as stream:
            staged = Path(stream.name)
            stream.write(json.dumps(turn).encode("utf-8"))
        staged.replace(file)
    except OSError as error:
        # 清理失败时优先报告原始写入错误
        if staged is not None:
            with suppress(OSError):
                staged.unlink()
        raise HookError("STATE_IO_FAILED", f"Cannot write {file}: {error}") from error


def reminder(event_name, route):
    filename = "main.md" if route == "main" else f"{route}-steer.md"
    file = PROMPTS / filename
    try:
        text = file.read_text(encoding="utf-8").strip()
        if not text:
            raise ValueError("Prompt is empty")
    except (OSError, ValueError) as error:
        raise HookError("MISSING_SOURCE", f"Cannot load {file}: {error}") from error
    return {
        "continue": True,
        "hookSpecificOutput": {
            "hookEventName": event_name,
            "additionalContext": f"<gpt-with-taste-{route}-steer>\n{text}\n</gpt-with-taste-{route}-steer>",
        },
    }


def evaluate(event, state_dir):
    event_name = event["hook_event_name"]
    skip = {"continue": True}

    if event_name == "SessionStart":
        # 通过开发者上下文加载完整主提示词
        return reminder(event_name, "main"), "main", "INJECTED"

    if event_name == "SubagentStart":
        # 记录已收到启动提醒的首轮 ID
        required_string(event, "session_id")
        child_id = required_string(event, "agent_id")
        turn_id = required_string(event, "turn_id")
        output = reminder(event_name, "sub")
        save_child(child_file(state_dir, child_id), turn_id)
        return output, "sub", "INJECTED"

    if event_name == "PostToolUse" and not WAIT_TOOL.fullmatch(required_string(event, "tool_name")):
        return skip, None, "UNSUPPORTED_TOOL"
    if event_name not in {"UserPromptSubmit", "PostToolUse"}:
        return skip, None, "UNSUPPORTED_EVENT"

    agent_id = event.get("agent_id")
    # 后续子代理事件可能只提供 session_id
    child_id = agent_id or event.get("session_id")
    file = child_file(state_dir, child_id) if isinstance(child_id, str) and child_id else None
    known_child, pending = pending_turn(file) if file else (False, None)

    if event_name == "UserPromptSubmit":
        if not (agent_id or known_child):
            return reminder(event_name, "user"), "user", "INJECTED"
        required_string(event, "session_id")
        turn_id = required_string(event, "turn_id")
        # 只跳过已收到启动提醒的首轮提交
        duplicate = pending == turn_id
        output = skip if duplicate else reminder(event_name, "sub")
        if pending is not None or not known_child:
            # 保留身份记录并清空待去重的轮次
            save_child(file, None)
        return output, "sub", "DEDUPLICATED" if duplicate else "INJECTED"

    if agent_id or known_child:
        return skip, None, "CHILD_RESULT"
    if "tool_response" not in event:
        raise HookError("MISSING_METADATA", "wait_agent requires tool_response")
    outcome = wait_outcome(event["tool_response"])
    if outcome is None:
        return skip, None, "NOT_COMPLETED"
    return reminder(event_name, "agent"), "agent", outcome


def audit(event, route, reason, emitted):
    # 只记录事件元数据和路由结果
    log = os.environ.get("GPT_WITH_TASTE_HOOK_AUDIT")
    if not log:
        return
    tool = event.get("tool_name")
    record = {
        "event": event.get("hook_event_name"),
        "sessionId": event.get("session_id"),
        "turnId": event.get("turn_id"),
        "agentId": event.get("agent_id"),
        "agentType": event.get("agent_type"),
        "tool": tool,
        "normalizedTool": "wait_agent" if isinstance(tool, str) and WAIT_TOOL.fullmatch(tool) else None,
        "toolUseId": event.get("tool_use_id"),
        "route": route,
        "reason": reason,
        "emitted": emitted,
        "injected": emitted,
    }
    try:
        with open(log, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(record) + "\n")
    except OSError as error:
        print(f"GPT with Taste Hook [AUDIT_WRITE_FAILED]: {error}", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=os.environ.get("PLUGIN_DATA"), help="Writable absolute path, defaulting to Codex's PLUGIN_DATA")
    args = parser.parse_args()
    if args.state_dir is None or not args.state_dir.is_absolute():
        parser.error("--state-dir or PLUGIN_DATA must point to an absolute path")

    event = {}
    try:
        incoming = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        if not isinstance(incoming, dict):
            raise ValueError("Expected a Codex hook event object")
        event = incoming
        required_string(event, "hook_event_name")
        if event.get("agent_id"):
            required_string(event, "agent_id")
        output, route, reason = evaluate(event, args.state_dir)
    except (ValueError, HookError) as error:
        code = error.code if isinstance(error, HookError) else "INVALID_INPUT"
        audit(event, None, code, False)
        print(f"GPT with Taste Hook [{code}]: {error}", file=sys.stderr)
        return 1

    audit(event, route, reason, "hookSpecificOutput" in output)
    print(json.dumps(output))
    return 0


if __name__ == "__main__":
    sys.exit(main())
