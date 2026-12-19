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

# --- Stop's own payload carries the closing message ----------------------------
# On Windows the transcript may not hold it for tens of seconds (observed: a
# finale only readable at the NEXT turn's first tool call), so the hook speaks
# `last_assistant_message` from its input instead of waiting for the file.

def run_stop(path, finale=None):
    payload = {"cwd": str(REPO_ROOT), "transcript_path": str(path), "session_id": "S1"}
    if finale is not None:
        payload["last_assistant_message"] = finale
    began = time.time()
    subprocess.run([sys.executable, str(REPO_ROOT / "hooks" / "stop.py")],
                   input=json.dumps(payload), capture_output=True, text=True,
                   env=os.environ.copy(), timeout=30)
    return time.time() - began


def run_pre_tool(path):
    subprocess.run([sys.executable, str(REPO_ROOT / "hooks" / "pre_tool_use.py")],
                   input=json.dumps({"cwd": str(REPO_ROOT), "transcript_path": str(path),
                                     "session_id": "S1", "tool_name": "Bash", "tool_input": {}}),
                   capture_output=True, text=True, env=os.environ.copy(), timeout=30)


spool.clear()
path = write("payload.jsonl", [prompt()])
commit_offset(str(path), path.stat().st_size)
append(path, notification())            # the reply is not in the file, and may not be for a long while
elapsed = run_stop(path, finale="All done. **Tests** are green.")
check("the finale is spoken from the payload, cleaned for the voice",
      queued_texts() == ["All done. Tests are green."], queued_texts())
check("without waiting on the transcript", elapsed < 5.0, elapsed)

spool.clear()
append(path, assistant("All done. **Tests** are green."))   # the row finally lands
run_pre_tool(path)
check("the row that lands late is not spoken a second time", queued_texts() == [], queued_texts())

spool.clear()
append(path, assistant("A later, different message."))
run_pre_tool(path)
check("but the next message is", queued_texts() == ["A later, different message."], queued_texts())

spool.clear()
path = write("both.jsonl", [prompt()])
commit_offset(str(path), path.stat().st_size)
append(path, assistant("Older text nobody heard."))
append(path, notification())
run_stop(path, finale="The new closing message.")
check("unread text and the payload's finale are spoken together, in order",
      queued_texts() == ["Older text nobody heard.\nThe new closing message."], queued_texts())

spool.clear()
path = write("landed.jsonl", [prompt()])
commit_offset(str(path), path.stat().st_size)
append(path, assistant("Closing words already in the file."))
run_stop(path, finale="Closing words already in the file.")
check("a finale already in the transcript is spoken once",
      queued_texts() == ["Closing words already in the file."], queued_texts())

report()
