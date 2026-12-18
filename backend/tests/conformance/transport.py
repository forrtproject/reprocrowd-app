"""Sanitized deterministic transports. No provider executable or credential is used."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


def main(protocol):
    case = sys.argv[1]
    received = sys.stdin.read()
    def emit(event): print(json.dumps(event), flush=True)
    if protocol == "agy-stream-json":
        # Like agy 1.6.0 with --input-format stream-json: stdin must be user messages, one JSON object per line.
        try:
            lines = [json.loads(line) for line in received.split("\n") if line.strip()]
            ok = len(lines) == 1 and isinstance(lines[0], dict) and lines[0].get("event") == "user" and isinstance(lines[0].get("message"), dict) and bool(lines[0]["message"].get("content"))
        except ValueError:
            ok = False
        if not ok:
            print("error: stream input message is missing the \"event\" field", file=sys.stderr)
            raise SystemExit(1)
    if case in ("timeout", "cancel"):
        if case == "cancel":
            # The host and the transport may be in different PID namespaces.
            # Let the descendant itself signal readiness while holding the lock.
            child = subprocess.Popen([sys.executable, "-c", """
import fcntl, os, sys, time
with open(sys.argv[1] + ".tmp", "w") as f:
    fcntl.flock(f, fcntl.LOCK_EX)
    os.replace(f.name, sys.argv[1])
    time.sleep(60)
""", sys.argv[2]])
            def reap(signum, frame):
                child.wait(timeout=3)
                raise SystemExit(128 + signum)
            signal.signal(signal.SIGTERM, reap)
        time.sleep(60)
    if case == "nonzero":
        print("fixture command failed", file=sys.stderr)
        raise SystemExit(3)
    if case == "terminal-error":
        if protocol == "agy-stream-json":  # sanitized from agy 1.6.0 with an unknown model; exit 0 here on purpose
            emit({"event": "result", "result": {"conversation_id": "", "status": "ERROR", "response": "", "finished_reason": "error",
                                                "error": "invalid model selection (--model \"fixture\" --effort \"\"): model fixture is not recognized"}})
            return
        if protocol == "codex-json":  # sanitized from codex-cli 0.167.0 with an unsupported model; exit 0 here on purpose
            emit({"type": "thread.started", "thread_id": "fixture"})
            emit({"type": "turn.started"})
            emit({"type": "error", "message": "The 'fixture' model is not supported when using Codex with a ChatGPT account."})
            emit({"type": "turn.failed", "error": {"message": "The 'fixture' model is not supported when using Codex with a ChatGPT account."}})
        else:
            emit({"type": "result", "subtype": "error_max_turns", "is_error": True, "result": "fixture error"} if protocol.startswith("claude") else {"type": "error", "error": {"message": "fixture error"}})
        return
    answer = {"targets": [{"type": "number", "description": "fixture", "expected": "2.31", "refs": ["sec3.p1.s1"]}]}
    if case == "mixed":
        print("not a JSON line", flush=True)
        print("[]", flush=True)
    if protocol == "claude-json":
        emit({"type": "result", "subtype": "success", "is_error": False, "result": "no answer" if case == "malformed" else json.dumps(answer)})
    elif protocol == "claude-stream-json":
        if case == "malformed":
            print("malformed opaque log", flush=True)
        else:
            emit({"type": "assistant", "message": {"content": [{"type": "text", "text": "Fixture completion."}]}})
            emit({"type": "user", "message": {"content": [{"type": "tool_result", "is_error": True, "content": "recoverable fixture tool error"}]}})
            emit({"type": "result", "subtype": "success", "is_error": False, "result": "done"})
    elif protocol == "opencode-json":
        if case == "malformed":
            print("malformed opaque log", flush=True)
        else:
            emit({"type": "text", "part": {"text": json.dumps(answer)}})
            emit({"type": "step_finish", "part": {"reason": "stop"}})
    elif protocol == "codex-json":
        if case == "malformed":
            print("malformed opaque log", flush=True)
        else:  # shapes from codex-cli 0.167.0 exec --json; a reconnect error followed by a completed turn is recoverable
            emit({"type": "thread.started", "thread_id": "fixture"})
            emit({"type": "turn.started"})
            if case == "mixed":
                emit({"type": "error", "message": "Reconnecting... 1/5 (fixture)"})
                emit({"type": "item.completed", "item": {"id": "item_0", "type": "error", "message": "fixture warning"}})
            emit({"type": "item.completed", "item": {"id": "item_1", "type": "agent_message", "text": "I will read the paper first."}})
            emit({"type": "item.started", "item": {"id": "item_2", "type": "command_execution", "command": "cat paper.txt", "aggregated_output": "", "exit_code": None, "status": "in_progress"}})
            emit({"type": "item.completed", "item": {"id": "item_2", "type": "command_execution", "command": "cat paper.txt", "aggregated_output": "no such file", "exit_code": 1, "status": "failed"}})
            emit({"type": "item.completed", "item": {"id": "item_3", "type": "agent_message", "text": json.dumps(answer)}})
            emit({"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 5, "reasoning_output_tokens": 0}})
    elif protocol == "agy-stream-json":
        if case == "malformed":
            print("malformed opaque log", flush=True)
        else:  # shapes from agy 1.6.0 --output-format stream-json; a failed (denied) tool step is recoverable
            emit({"event": "init", "conversation_id": "fixture", "init": {"model": "fixture-model", "cwd": ".", "tools": ["read_file", "run_command"], "permission_mode": "always-proceed"}})
            emit({"event": "step_update", "step_update": {"conversation_id": "fixture", "step_index": 0, "state": "DONE", "step_type": "user_input"}})
            emit({"event": "step_update", "step_update": {"conversation_id": "fixture", "step_index": 1, "state": "ACTIVE", "step_type": "tool", "tool_name": "run_command",
                                                          "tool_info": {"name": "run_command", "parameters": {"CommandLine": "cat paper.txt"}}}})
            emit({"event": "step_update", "step_update": {"conversation_id": "fixture", "step_index": 1, "state": "ERROR", "step_type": "tool", "tool_name": "run_command",
                                                          "tool_info": {"name": "run_command", "parameters": {"CommandLine": "cat paper.txt"},
                                                                        "error": {"type": "TOOL_ERROR", "message": "Permission denied for unsandboxed(cat paper.txt). Matches user-configured deny rule."}}}})
            text = json.dumps(answer)
            for i, part in enumerate((text[:20], text[20:], "\n")):
                emit({"event": "step_update", "step_update": {"conversation_id": "fixture", "step_index": 2, "state": "DONE" if i == 2 else "ACTIVE", "step_type": "agent_response", "text_delta": part}})
            usage = {"input_tokens": 10, "output_tokens": 5, "thinking_tokens": 2, "cache_read_tokens": 3, "total_tokens": 15}
            emit({"event": "result", "result": {"conversation_id": "fixture", "status": "SUCCESS", "response": text + "\n", "duration_seconds": 0.1, "num_turns": 1, "usage": usage}})
    else:
        print("no answer" if case == "malformed" else json.dumps(answer), flush=True)
