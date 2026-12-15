"""Spielt Claude Code nach: gibt stream-json aus, ändert eine Datei und committet (mit KI-Zeile, die Forge entfernen muss)."""
import json
import subprocess
import sys

args = sys.argv[1:]
prompt = args[args.index("-p") + 1]
resume = args[args.index("--resume") + 1] if "--resume" in args else None


def out(ev):
    print(json.dumps(ev), flush=True)


out({"type": "system", "subtype": "init", "session_id": resume or "sess-1"})
out({"type": "assistant", "message": {"content": [{"type": "text", "text": "Ich schaue mir das an."},
                                                  {"type": "tool_use", "name": "TodoWrite", "input": {"todos": [
                                                      {"content": "Datei anlegen", "status": "completed"},
                                                      {"content": "Testen", "status": "in_progress"}]}},
                                                  {"type": "tool_use", "name": "Write", "input": {"file_path": "hallo.txt"}}]}})
if "frage" in prompt.lower():
    out({"type": "result", "subtype": "success", "result": "Die Antwort ist 42.", "total_cost_usd": 0.01, "num_turns": 1, "session_id": "sess-1"})
    sys.exit(0)
with open("hallo.txt", "a", encoding="utf-8") as f:
    f.write(prompt + "\n")
subprocess.run(["git", "add", "-A"], check=True)
subprocess.run(["git", "commit", "-q", "-m", f"{prompt[:40]}\n\nCo-Authored-By: Claude <noreply@anthropic.com>"], check=True)
out({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "python -m pytest -q"}}]}})
out({"type": "result", "subtype": "success", "result": f"Erledigt: {prompt}", "total_cost_usd": 0.12, "num_turns": 4,
     "session_id": resume or "sess-1"})
