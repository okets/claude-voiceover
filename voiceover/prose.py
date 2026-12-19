"""Prose tailing for the 'narrator' interaction level.

Narrator mode speaks Claude's ACTUAL words from the session transcript -
main-thread assistant text only - instead of tool play-by-play. Hooks call
peek_new_prose() to read everything written since the last narration, speak
it, and commit_offset() only when the utterance was actually dispatched, so
text that lost a race against playing audio is retried at the next hook.

State: data_dir()/prose_state.json maps transcript path -> byte offset of
the last fully-narrated line. Transcripts are append-only JSONL, so a byte
offset is a complete, restart-safe cursor. Stdlib only.
"""

import datetime
import hashlib
import json
import re
import time
from pathlib import Path

from .settings import data_dir
from .transcript import is_status_notice

_STATE_FILE_NAME = "prose_state.json"
_SPOKEN_FILE_NAME = "prose_spoken.json"
_SPOKEN_TTL_SECONDS = 600  # a closing message's row lands within seconds, never minutes
_MAX_TRACKED_TRANSCRIPTS = 20


def peek_new_prose(transcript_path):
    """Return (speech_text, new_offset) for unread main-thread assistant text.

    speech_text is None when there is nothing new to say. The stored offset
    is NOT advanced - call commit_offset(transcript_path, new_offset) after
    the text was actually spoken."""
    text, offset, _shown = peek_new_prose_stamped(transcript_path)
    return text, offset


def peek_new_prose_stamped(transcript_path):
    """peek_new_prose(), plus `shown`: when the first unread prose row was
    written (unix seconds, from its transcript timestamp), or None."""
    try:
        path = Path(transcript_path)
        if not path.is_file():
            return None, 0, None
        start = _read_offset(str(path))
        size = path.stat().st_size
        if start is None:
            # First time narrating this transcript: start from NOW, not from
            # the whole session's backlog.
            commit_offset(str(path), size)
            return None, size, None
        if size < start:
            start = 0  # transcript replaced/truncated - start over
        with open(path, "rb") as handle:
            handle.seek(start)
            blob = handle.read()
        # Only consume complete lines; a line still being written stays unread.
        last_newline = blob.rfind(b"\n")
        if last_newline < 0:
            return None, start, None
        new_offset = start + last_newline + 1
        texts, shown = [], None
        already_spoken = _spoken_digests(str(path))
        for line in blob[: last_newline + 1].splitlines():
            text = _assistant_text(line)
            if text and already_spoken and _digest(clean_for_speech(text)) in already_spoken:
                continue  # a closing message the stop hook spoke from its payload
            if text:
                texts.append(text)
                if shown is None:
                    shown = _row_time(line)
        speech = clean_for_speech("\n\n".join(texts)) if texts else None
        return (speech or None), new_offset, (shown if speech else None)
    except Exception:
        return None, 0, None


def _row_time(line):
    """A transcript row's ISO timestamp as unix seconds, or None."""
    try:
        stamp = json.loads(line).get("timestamp")
        return datetime.datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def commit_offset(transcript_path, offset) -> None:
    """Remember that everything before offset has been narrated."""
    try:
        state = _load_state()
        # Re-insert so dict order is least -> most recently narrated; the
        # cap below then evicts the stalest transcript, never this one.
        state.pop(str(transcript_path), None)
        state[str(transcript_path)] = int(offset)
        # Keep the state file from growing without bound across sessions.
        excess = len(state) - _MAX_TRACKED_TRANSCRIPTS
        for key in list(state)[:excess] if excess > 0 else ():
            del state[key]
        state_path = data_dir() / _STATE_FILE_NAME
        with open(state_path, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
    except Exception:
        pass


def closing_speech(unread, finale):
    """What the stop hook speaks, and whether `finale` was not yet in the
    transcript: the unread prose, then the closing message from Stop's own
    payload unless the unread prose already ends with it.

    The transcript can lag the payload by tens of seconds on Windows, so the
    payload is the source of truth for the closing message."""
    spoken_finale = clean_for_speech(finale) if isinstance(finale, str) else ""
    if not spoken_finale:
        return unread, False
    if unread and unread.endswith(spoken_finale):
        return unread, False
    return ("%s\n%s" % (unread, spoken_finale) if unread else spoken_finale), True


def note_spoken(transcript_path, markdown) -> None:
    """Remember a message spoken without its transcript row, so the row, when
    it finally lands, is skipped instead of being narrated a turn late."""
    try:
        speech = clean_for_speech(markdown)
        state = _load_spoken()
        now = time.time()
        key = str(transcript_path)
        recent = [entry for entry in state.get(key, []) if now - entry[1] < _SPOKEN_TTL_SECONDS]
        recent.append([_digest(speech), now])
        state = {path: entries for path, entries in state.items()
                 if any(now - entry[1] < _SPOKEN_TTL_SECONDS for entry in entries)}
        state[key] = recent
        with open(data_dir() / _SPOKEN_FILE_NAME, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
    except Exception:
        pass


def _spoken_digests(transcript_path) -> set:
    now = time.time()
    return {digest for digest, stamp in _load_spoken().get(transcript_path, [])
            if now - stamp < _SPOKEN_TTL_SECONDS}


def _load_spoken() -> dict:
    try:
        with open(data_dir() / _SPOKEN_FILE_NAME, encoding="utf-8") as handle:
            state = json.load(handle)
        return state if isinstance(state, dict) else {}
    except Exception:
        return {}


def _digest(speech) -> str:
    return hashlib.sha1(speech.encode("utf-8")).hexdigest()[:16]


def skip_unread(transcript_path) -> None:
    """Mark everything written so far as narrated - someone else (the mod)
    already spoke it - so a later fallback never replays it."""
    _text, offset = peek_new_prose(transcript_path)
    if offset:
        commit_offset(transcript_path, offset)


def _read_offset(transcript_path):
    """Stored offset, or None when this transcript was never narrated."""
    state = _load_state()
    if transcript_path not in state:
        return None
    try:
        return int(state[transcript_path])
    except (TypeError, ValueError):
        return 0


def _load_state() -> dict:
    try:
        with open(data_dir() / _STATE_FILE_NAME, encoding="utf-8") as handle:
            state = json.load(handle)
        return state if isinstance(state, dict) else {}
    except Exception:
        return {}


def _assistant_text(line):
    """Main-thread assistant prose from one transcript JSONL line, or None."""
    try:
        entry = json.loads(line)
    except Exception:
        return None
    if not isinstance(entry, dict) or entry.get("type") != "assistant":
        return None
    if entry.get("isSidechain") or entry.get("isMeta"):
        return None
    if is_status_notice(entry):
        return None
    message = entry.get("message") or {}
    content = message.get("content")
    if isinstance(content, str):
        return content.strip() or None
    if not isinstance(content, list):
        return None
    parts = [
        block.get("text", "").strip()
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    ]
    joined = "\n\n".join(part for part in parts if part)
    return joined or None


# --- markdown -> speakable text ---------------------------------------------

_CODE_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_UNCLOSED_FENCE_RE = re.compile(r"```.*\Z", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`]*)`")
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_HEADER_RE = re.compile(r"^#{1,6}\s*", re.MULTILINE)
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+", re.MULTILINE)
_EMPHASIS_RE = re.compile(r"(\*\*|__|\*|_)(?=\S)(.+?)(?<=\S)\1")
_TABLE_ROW_RE = re.compile(r"^\s*\|.*\|\s*$", re.MULTILINE)
_BLOCKQUOTE_RE = re.compile(r"^\s*>\s?", re.MULTILINE)
_HRULE_RE = re.compile(r"^\s*([-*_]\s*){3,}$", re.MULTILINE)


def clean_for_speech(markdown_text) -> str:
    """Markdown prose -> something worth hearing.

    Code blocks become a brief spoken cue; tables, rules, and link targets
    disappear; emphasis and header markup is stripped to plain sentences."""
    text = markdown_text
    text = _CODE_FENCE_RE.sub(" ...code snippet... ", text)
    text = _UNCLOSED_FENCE_RE.sub(" ...code snippet... ", text)
    text = _INLINE_CODE_RE.sub(r"\1", text)
    text = _LINK_RE.sub(r"\1", text)
    text = _TABLE_ROW_RE.sub("", text)
    text = _HRULE_RE.sub("", text)
    text = _HEADER_RE.sub("", text)
    text = _BULLET_RE.sub("", text)
    text = _BLOCKQUOTE_RE.sub("", text)
    text = _EMPHASIS_RE.sub(r"\2", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{2,}", "\n", text)
    return text.strip()
