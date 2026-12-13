"""Text matching and slicing for audio-derived word times (no model dependency)."""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any


def text_key(text: str) -> str:
    # Case, punctuation and whitespace edits do not change spoken words.
    return "".join(char.casefold() for char in text if char.isalnum())


def audio_identity(path: Path) -> dict[str, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
            "ctime_ns": stat.st_ctime_ns, "inode": stat.st_ino}


def validated_words(text: str, values: Any) -> list[dict[str, Any]] | None:
    """Reject stale, incomplete, nonfinite or backwards word data as a unit.

    Whisper can give a short word zero duration. Keep its acoustic anchor;
    callers must never export a cue containing only zero-duration words.
    Punctuation-only tokens carry no additional speech and may be omitted.
    """
    if not isinstance(values, list) or not values:
        return None
    result = []
    previous = 0.0
    for value in values:
        if not isinstance(value, dict) or not isinstance(value.get("word"), str):
            return None
        try:
            start, end = float(value["start"]), float(value["end"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end < start:
            return None
        if not text_key(value["word"]):
            continue
        if start < previous - 0.001:
            return None
        result.append({"word": value["word"], "start": start, "end": end})
        previous = end
    if (not result or result[-1]["end"] <= result[0]["start"]
            or text_key(text) != text_key("".join(w["word"] for w in result))):
        return None
    return result


def partition_words(parts: list[str], values: Any) -> list[list[dict[str, Any]]] | None:
    """Partition at existing acoustic word boundaries without interpolating."""
    words = validated_words(" ".join(parts), values)
    if words is None:
        return None
    result = []
    cursor = 0
    for part in parts:
        target = text_key(part)
        selected = []
        consumed = ""
        while cursor < len(words) and len(consumed) < len(target):
            word = words[cursor]
            consumed += text_key(word["word"])
            selected.append(dict(word))
            cursor += 1
        if not selected or consumed != target:
            return None
        result.append(selected)
    return result if cursor == len(words) else None


def display_word_times(parts: list[str], values: Any) -> list[tuple[float, float]] | None:
    """Match display tokens, including contractions, to acoustic word spans."""
    words = validated_words(" ".join(parts), values)
    if words is None:
        return None
    spans = []
    for word in words:
        spans.extend([(word["start"], word["end"])] * len(text_key(word["word"])))
    result = []
    offset = 0
    for part in parts:
        size = len(text_key(part))
        if not size:
            # Punctuation belongs to the neighbouring spoken token.
            anchor = spans[offset][0] if offset < len(spans) else spans[-1][1]
            result.append((anchor, anchor))
            continue
        result.append((spans[offset][0], spans[offset + size - 1][1]))
        offset += size
    # Do not manufacture a boundary inside an indivisible acoustic token.
    if any(a[1] > b[0] + 0.001 for a, b in zip(result, result[1:])):
        return None
    return result
