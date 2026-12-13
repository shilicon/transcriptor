"""Read-only mapping from displayed transcript text to original audio times."""
from __future__ import annotations

import json
import math
import re
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any


def validated_words(segment: dict[str, Any]) -> list[dict[str, Any]]:
    words = segment.get("words")
    if not isinstance(words, list) or not words:
        return []
    last = float(segment['start']) - 0.5
    normalized = []
    try:
        for word in words:
            start, end = float(word['start']), float(word['end'])
            if (not isinstance(word['word'], str) or not word['word'].strip()
                    or not math.isfinite(start) or not math.isfinite(end)
                    or start < last - .05 or end < start
                    or end > float(segment['end']) + .5):
                return []
            last = end
            normalized.append(dict(word, start=start, end=end))
        if ''.join(''.join(w['word'] for w in words).split()) != ''.join(segment['text'].split()):
            return []
    except (KeyError, TypeError, ValueError, OverflowError):
        return []
    return normalized


# Keep contractions together. Unspaced Chinese text can be sought by character.
_HAN = r"\u3400-\u9fff\U00020000-\U000323af"
_LETTERS = rf"[^\W_{_HAN}]+"
_TOKEN = re.compile(rf"[{_HAN}]|{_LETTERS}(?:['’]{_LETTERS})*")
Span = tuple[float, float]


def _key(text: str) -> str:
    return text.casefold().replace("’", "'")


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
    words = validated_words(segment)
    tokens = _TOKEN.findall(segment["text"])
    if not words:
        return tokens, _distribute(tokens, start, end), False

    # Whisper sometimes splits one displayed word into subwords, or packs
    # multiple Han characters into one token. Match by non-space offsets.
    times = []
    for word in words:
        chars = "".join(word["word"].split())
        left = min(end, max(start, word["start"]))
        right = max(left, min(end, word["end"]))
        content = [i for i, c in enumerate(chars) if c.isalnum()]
        if not content:
            times.extend([(left, right)] * len(chars))
            continue
        a, b = content[0], content[-1] + 1
        times.extend([(left, left)] * a)
        times.extend(_distribute(list(chars[a:b]), left, right))
        times.extend([(right, right)] * (len(chars) - b))
    spans = []
    offset = consumed = 0
    for match in _TOKEN.finditer(segment["text"]):
        offset += len("".join(segment["text"][consumed:match.start()].split()))
        last = offset + len(match[0])
        left, right = times[offset][0], times[last - 1][1]
        spans.append((left, right))
        offset, consumed = last, match.end()
    _fill_empty(tokens, spans, start, end)
    return tokens, spans, True


def _align(source: list[str], spans: list[Span], target: list[str],
           start: float, end: float) -> list[Span]:
    if not spans:
        return _distribute(target, start, end)
    a, b = list(map(_key, source)), list(map(_key, target))
    if a == b:
        return spans
    result = []
    matcher = SequenceMatcher(None, a, b, autojunk=max(len(a), len(b)) > 600)
    for tag, i, j, u, v in matcher.get_opcodes():
        if tag == "equal":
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
