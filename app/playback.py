"""Read-only mapping from displayed transcript text to original audio times."""
from __future__ import annotations

import json
import re
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from .word_timing import display_word_times, segment_words, text_key


# Keep contractions together. Unspaced Chinese text can be sought by character.
_HAN = r"\u3400-\u9fff\U00020000-\U000323af"
_LETTERS = rf"[^\W_{_HAN}]+"
_TOKEN = re.compile(rf"[{_HAN}]|{_LETTERS}(?:['’]{_LETTERS})*")
Span = tuple[float, float]


def _distribute(tokens: list[str], start: float, end: float) -> list[Span]:
    """Estimate within this short interval only, never across other anchors."""
    if not tokens:
        return []
    weights = [len(token) + 1 for token in tokens]
    unit = max(0, end - start) / sum(weights)
    spans = []
    cursor = start
    for weight in weights:
        spans.append((cursor, cursor + weight * unit))
        cursor += weight * unit
    spans[-1] = (spans[-1][0], max(start, end))
    return spans


def _fill_empty(tokens: list[str], spans: list[Span], start: float, end: float) -> None:
    """Give zero-length Whisper tokens and insertions a local seek interval."""
    i = 0
    while i < len(spans):
        if spans[i][1] > spans[i][0]:
            i += 1
            continue
        first = i
        while i < len(spans) and spans[i][1] <= spans[i][0]:
            i += 1
        left = spans[first - 1][1] if first else start
        right = spans[i][0] if i < len(spans) else end
        if right - left < 0.04 * (i - first):
            if first:
                first -= 1
                left, right = spans[first]
            elif i < len(spans):
                left, right = spans[i]
                i += 1
        spans[first:i] = _distribute(tokens[first:i], left, right)


def _source(segment: dict) -> tuple[list[str], list[Span], bool]:
    start, end = segment["start"], segment["end"]
    tokens = _TOKEN.findall(segment["text"])
    words = segment_words(segment, tolerance=0.5)
    spans = display_word_times(tokens, words, interpolate=True)
    if spans is None:
        return tokens, _distribute(tokens, start, end), False
    spans = [(max(start, min(end, a)), max(start, min(end, b))) for a, b in spans]
    _fill_empty(tokens, spans, start, end)
    return tokens, spans, True


def _align(source: list[str], spans: list[Span], target: list[str],
           start: float, end: float) -> list[Span]:
    if not spans:
        return _distribute(target, start, end)
    a, b = list(map(text_key, source)), list(map(text_key, target))
    if a == b:
        return spans
    # A spelling change or a merged term (e.g. "a 100" → "A100")
    # can still have exactly the same spoken character sequence.
    if "".join(a) == "".join(b):
        times = display_word_times(target, [
            dict(word=word, start=left, end=right)
            for word, (left, right) in zip(source, spans)
        ], interpolate=True)
        if times is not None:
            return times
    result = []
    matcher = SequenceMatcher(None, a, b, autojunk=max(len(a), len(b)) > 600)
    for tag, i, j, u, v in matcher.get_opcodes():
        if tag == "equal":
            result.extend(spans[i:j])
        elif tag == "replace" and j - i == v - u:
            result.extend(spans[i:j])
        elif tag == "replace":
            result.extend(_distribute(target[u:v], spans[i][0], spans[j - 1][1]))
        elif tag == "insert":
            left = result[-1][1] if result else start
            right = spans[i][0] if i < len(spans) else end
            result.extend(_distribute(target[u:v], left, right))
    _fill_empty(target, result, start, end)
    return result


def _with_cached_words(segments: list[dict], cache: Path) -> list[dict]:
    try:
        if cache.is_symlink() or not cache.is_file():
            return segments
        data = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return segments
    if not isinstance(data, list) or len(data) != len(segments):
        return segments
    # _source validates cached text and timestamps against every ASR chunk.
    return [segment if segment.get("words") else dict(segment, words=words)
            for segment, words in zip(segments, data)]


def playback_map(job: dict, cache: Path | None = None) -> dict:
    """Return UTF-16 ranges for AppKit without mutating saved text or subtitles."""
    paragraphs = job.get("paragraphs") or []
    segments = job.get("raw_segments") or job.get("segments") or []
    if cache is not None and job.get("raw_segments"):
        segments = _with_cached_words(segments, cache)
    rows: list[list[dict]] = [[] for _ in paragraphs]
    estimated = not segments
    first = cursor = 0
    while first < len(paragraphs):
        start = paragraphs[first]["start"]
        last = first
        begin = cursor
        # Sentence splitting can put a paragraph boundary *inside* one ASR
        # segment. Match those paragraphs together so no word is used twice.
        while True:
            next_start = (paragraphs[last + 1]["start"] if last + 1 < len(paragraphs)
                          else (job.get("audio") or {}).get("duration"))
            end = paragraphs[last].get("end") or next_start or start
            while cursor < len(segments) and segments[cursor]["start"] < end - 1e-6:
                cursor += 1
            if (last + 1 == len(paragraphs) or cursor == begin
                    or segments[cursor - 1]["end"] <= next_start + 1e-6):
                break
            last += 1

        source, spans = [], []
        for segment in segments[begin:cursor]:
            if segment["end"] <= start:
                continue
            tokens, intervals, measured = _source(segment)
            estimated |= not measured
            source.extend(tokens)
            spans.extend(intervals)

        target, ranges = [], []
        for index in range(first, last + 1):
            text = paragraphs[index]["text"]
            consumed = offset = 0
            for match in _TOKEN.finditer(text):
                offset += len(text[consumed:match.start()].encode("utf-16-le")) // 2
                length = len(match[0].encode("utf-16-le")) // 2
                ranges.append((index, offset, length))
                target.append(match[0])
                consumed, offset = match.end(), offset + length
        aligned = _align(source, spans, target, start, end)
        for (index, offset, length), (left, right) in zip(ranges, aligned):
            rows[index].append(dict(offset=offset, length=length, start=left, end=right))
        first = last + 1
    return {"rows": rows, "estimated": estimated}
