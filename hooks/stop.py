#!/usr/bin/env python3
"""Stop hook: speak a completion summary for the finished request cycle.

Reads the Stop payload from stdin. Concise and tools speak
completion_message(cycle_stats(transcript_path)); narrator queues Claude's
unread prose plus the closing message from this hook's own input (the
transcript can lag it by tens of seconds on Windows), or plays the decide
sound when there is nothing to say; quiet
plays the decide sound; stop_hook_active is skipped to avoid announcement
loops. Never blocks, never prints to stdout, always exits 0.
"""

import json
import sys
import time
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_ROOT))

# Ends as soon as the finale lands, so the cap only costs a turn that wrote
# nothing; it sits well inside the hook's 30 second timeout.
_FLUSH_POLLS = 20
_FLUSH_POLL_SECONDS = 0.5


def wait_for_finale(transcript_path) -> int:
    """Block until the turn's closing message is in the transcript, or the cap
    runs out. Returns how many times it waited.

    Claude Code writes that message after Stop fires - ~0.5s on a quiet
    machine, several seconds under load on Windows. The wait ends on the
    message itself, never on "some text is unread": older unread text would
    end it at once and push the real finale a whole turn late."""
    from voiceover.transcript import turn_finished

    waits = 0
    while waits < _FLUSH_POLLS and not turn_finished(transcript_path):
        time.sleep(_FLUSH_POLL_SECONDS)
        waits += 1
    return waits


def main():
    payload = json.load(sys.stdin)

    # A Stop hook already continued this turn; narrating again would loop.
    if payload.get("stop_hook_active"):
        return

    from voiceover.settings import get_interaction_level
    from voiceover.speech import play_sound, speak
    from voiceover.templates import completion_message
    from voiceover.transcript import cycle_stats

    from voiceover import lease, narrator

    session = payload.get("session_id")
    cwd = narrator.pinned_cwd(session, payload.get("cwd"))
    level = get_interaction_level(cwd)
    if level != "narrator":
        # The turn is over and nothing narrates it now (the level may have
        # changed mid-turn): never leave an engine held for it.
        lease.release(cwd, session)
    if level == "silent":
        return
    if level == "quiet":
        play_sound("decide", cwd=cwd)
        return

    transcript_path = payload.get("transcript_path", "")
    if not transcript_path:
        if level == "narrator":
            lease.release(cwd, session)  # the turn is over, even with nothing to read
        return

    if level == "narrator":
        if narrator.headless():
            return
        if narrator.stands_down(session, transcript_path):
            return  # the mod ends this turn itself (turn.complete)
        from voiceover.debuglog import log as _log
        from voiceover.prose import (closing_speech, commit_offset, note_spoken,
                                     peek_new_prose_stamped)
        from voiceover.speech import ensure_drainer, enqueue_speech
        import os as _os
        spoken = False
        try:
            _log("stop", "enter size=%s" % _os.path.getsize(transcript_path), cwd)
            finale = payload.get("last_assistant_message")
            waits = 0
            if not (isinstance(finale, str) and finale.strip()):
                finale = None  # older Claude Code: only the transcript has it
                waits = wait_for_finale(transcript_path)
            prose, offset, shown = peek_new_prose_stamped(transcript_path)
            speech, from_payload = closing_speech(prose, finale)
            _log("stop", "unread=%d chars, payload finale=%s, waits=%d, size=%s" % (
                len(prose or ""), from_payload, waits, _os.path.getsize(transcript_path)), cwd)
            spoken = bool(speech)
            if speech and enqueue_speech(speech, cwd=cwd, full=True, session=session,
                                         shown=shown, source="stop"):
                # The finale is Claude's own closing words. It goes to the BACK
                # of the queue: order is what makes narration followable.
                commit_offset(transcript_path, offset)
                if from_payload:
                    note_spoken(transcript_path, finale)  # its row may land later
            ensure_drainer(cwd)
        finally:
            # The turn is over, whatever went wrong above: the engine goes
            # once the finale has played. A turn with nothing left to say ends
            # on the chime instead - narrator mode only ever speaks Claude's
            # own words.
            narrator.turn_end(cwd, session, spoken=spoken)
        return

    stats = cycle_stats(transcript_path)
    # Same flush race: wait briefly for the final response text so simple
    # turns can speak Claude's actual answer rather than a generic template.
    for _ in range(6):
        if stats.final_response_text:
            break
        time.sleep(0.5)
        stats = cycle_stats(transcript_path)
    text = completion_message(stats)
    if text:
        # full=True: the closing message is Claude's own prose, not tool
        # chatter, so the word budget for announcements must not clip it.
        speak(text, min_level="concise", cwd=cwd, interrupt=True, full=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
