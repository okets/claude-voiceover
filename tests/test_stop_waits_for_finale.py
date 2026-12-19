"""The stop hook waits for the turn's closing message, never settles for older text.

Observed on Windows: a turn's closing message reaches the transcript a few
seconds AFTER Stop fires. When an older message was still unread (a turn that
ended without a hook, an interrupt), the hook found that older text at once,
spoke it, and moved on - leaving the new closing message for the NEXT turn's
stop. Every stop then spoke the turn before, minutes late, and the lag fed
itself.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _harness import check, isolate, report, REPO_ROOT

isolate()
from voiceover import spool
from voiceover.prose import commit_offset
from voiceover.settings import set_setting
from voiceover.transcript import turn_finished

set_setting("interaction_level", "narrator")
set_setting("tts_engine", "kokoro")
set_setting("voice", "bf_emma")

transcripts = Path(os.environ["VOICEOVER_DATA_DIR"]) / "tx"
transcripts.mkdir(parents=True, exist_ok=True)


def assistant(text, stop_reason="end_turn"):
    content = [{"type": "text", "text": text}] if text else []
    return {"type": "assistant", "isSidechain": False,
            "message": {"role": "assistant", "model": "claude-fable-5-1",
                        "stop_reason": stop_reason, "content": content}}


def tool_use():
    return {"type": "assistant", "isSidechain": False,
            "message": {"role": "assistant", "stop_reason": "tool_use",
                        "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]}}


def tool_result():
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}}


def prompt(text="go"):
    return {"type": "user", "message": {"role": "user", "content": text}}


def notification():
    return {"type": "user", "message": {"role": "user",
            "content": "<task-notification>build step done</task-notification>"}}


def write(name, rows):
    path = transcripts / name
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def append(path, row):
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


def queued_texts():
    return [json.loads(p.read_text())["text"] for p in sorted(spool.queue_dir().glob("*.json"))]


# --- turn_finished: has the closing message of this turn landed? -------------
check("a closing message ends the turn",
      turn_finished(str(write("a.jsonl", [prompt(), assistant("Done.")]))))
check("text before a tool call is not the end",
      not turn_finished(str(write("b.jsonl", [prompt(), assistant("Running it.", "tool_use"), tool_use()]))))
check("a tool result in between is not the end",
      not turn_finished(str(write("c.jsonl", [prompt(), tool_use(), tool_result()]))))
check("the previous turn's closing message does not end this turn",
      not turn_finished(str(write("d.jsonl", [prompt(), assistant("Old."), prompt("next")]))))
check("nor does it end a notification-driven turn",
      not turn_finished(str(write("e.jsonl", [prompt(), assistant("Old."), notification()]))))
check("a closing message after a notification does",
      turn_finished(str(write("f.jsonl", [prompt(), assistant("Old."), notification(), assistant("New.")]))))
check("a closing message with no text still ends the turn",
      turn_finished(str(write("g.jsonl", [prompt(), tool_use(), tool_result(), assistant("")]))))
check("an unreadable transcript is not finished", not turn_finished(str(transcripts / "missing.jsonl")))

# --- THE POINT: older unread text must not stand in for the finale --------------
spool.clear()
path = write("stale.jsonl", [prompt()])
commit_offset(str(path), path.stat().st_size)
append(path, assistant("Old finale nobody heard."))
append(path, notification())            # the new turn has started; its reply is not flushed yet

started = time.time()
proc = subprocess.Popen(
    [sys.executable, str(REPO_ROOT / "hooks" / "stop.py")],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    text=True, env=os.environ.copy())
proc.stdin.write(json.dumps({"cwd": str(REPO_ROOT), "transcript_path": str(path),
                             "session_id": "S1"}))
proc.stdin.close()
time.sleep(2.0)                          # the hook is polling by now
append(path, assistant("New finale, just flushed."))
proc.wait(timeout=30)

spoken = " ".join(queued_texts())
check("the new finale is spoken", "New finale, just flushed." in spoken, queued_texts())
check("the older unread text is not dropped", "Old finale nobody heard." in spoken, queued_texts())
check("it did not wait out the whole cap", time.time() - started < 8.0, time.time() - started)

# and nothing is left behind to be read a turn late
spool.clear()
subprocess.run([sys.executable, str(REPO_ROOT / "hooks" / "stop.py")],
               input=json.dumps({"cwd": str(REPO_ROOT), "transcript_path": str(path),
                                 "session_id": "S1"}),
               capture_output=True, text=True, env=os.environ.copy(), timeout=30)
check("a second stop finds nothing left unread",
      not any("finale" in t for t in queued_texts()), queued_texts())

report()
