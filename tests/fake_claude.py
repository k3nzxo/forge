"""Fake Claude Code: prints stream-json, changes a file and commits (with an AI trailer that Forge must remove)."""
import json
import subprocess
import sys

args = sys.argv[1:]
prompt = args[args.index("-p") + 1]
resume = args[args.index("--resume") + 1] if "--resume" in args else None


def out(ev):
    print(json.dumps(ev), flush=True)


out({"type": "system", "subtype": "init", "session_id": resume or "sess-1"})
out({"type": "assistant", "message": {"content": [{"type": "text", "text": "Looking into it."},
                                                  {"type": "tool_use", "name": "TodoWrite", "input": {"todos": [
                                                      {"content": "Create file", "status": "completed"},
                                                      {"content": "Test", "status": "in_progress"}]}},
                                                  {"type": "tool_use", "name": "Write", "input": {"file_path": "hallo.txt"}}]}})
if "question" in prompt.lower():
    out({"type": "result", "subtype": "success", "result": "The answer is 42.", "total_cost_usd": 0.01, "num_turns": 1, "session_id": "sess-1"})
    sys.exit(0)
with open("hallo.txt", "a", encoding="utf-8") as f:
    f.write(prompt + "\n")
subprocess.run(["git", "add", "-A"], check=True)
subprocess.run(["git", "commit", "-q", "-m", f"{prompt[:40]}\n\nCo-Authored-By: Claude <noreply@anthropic.com>"], check=True)
out({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "python -m pytest -q"}}]}})
out({"type": "result", "subtype": "success", "result": f"Done: {prompt}", "total_cost_usd": 0.12, "num_turns": 4,
     "session_id": resume or "sess-1"})
