from __future__ import annotations

import re
from typing import Any, Iterator

from .audio_activity import audio_activity_end
from .utils import job_dir
from .word_timing import partition_words, text_boundaries, validated_words

MAX_SUBTITLE_CHARS = 42
BREAK_CHARS = "，。！？；、,.!?;:： "
_EPSILON = 0.01
# Subtitles are split at sentence fragments; terminal commas/periods make the
# resulting cues look unfinished.  Keep ?! because they carry meaning, and
# keep closing quotes while removing punctuation immediately inside them.
_TRAILING_SOFT_PUNCT = re.compile(r"([,，.。;；:：、…]+)([\"'”’)\]]*)$")


def _clean(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _clean_multiline(text: Any) -> str:
    lines = []
    for part in str(text or "").splitlines():
        line = _TRAILING_SOFT_PUNCT.sub(r"\2", _clean(part)).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def _split_text(text: str, max_chars: int = MAX_SUBTITLE_CHARS) -> list[str]:
    text = _clean(text)
    if not text:
        return []

    chunks: list[str] = []
    while len(text) > max_chars:
        window = text[:max_chars]
        cut = -1
        lower = max(8, int(max_chars * 0.55))
        for index in range(len(window) - 1, lower - 1, -1):
            if window[index] in BREAK_CHARS:
                cut = index + 1
                break
        if cut <= 0:
            for index, char in enumerate(text[max_chars:max_chars + 12]):
                if char in BREAK_CHARS:
                    cut = max_chars + index + 1
                    break
        if cut <= 0:
            cut = max_chars
        chunk = text[:cut].strip()
        if chunk:
            chunks.append(chunk)
        text = text[cut:].strip()

    if text:
        chunks.append(text)
    return chunks


def _find_cut(text: str, target: int) -> int:
    if target <= 0:
        return 1
    if target >= len(text):
        return len(text)
    for index in range(target, max(0, target // 2) - 1, -1):
        if index > 0 and text[index - 1] in BREAK_CHARS:
            return index
    for index in range(target, min(len(text), target + 10)):
        if text[index] in BREAK_CHARS:
            return index + 1
    return target


def _split_by_weights(text: str, weights: list[int]) -> list[str]:
    text = _clean(text)
    count = len(weights)
    if count <= 1:
        return [text]
    if not text:
        return [""] * count

    chunks: list[str] = []
    remaining = text
    for index in range(count - 1):
        remaining_slots = count - index - 1
        remaining_weight = sum(weights[index:]) or (count - index)
        target = round(len(remaining) * weights[index] / remaining_weight)
        target = max(1, min(len(remaining) - remaining_slots, target))
        cut = _find_cut(remaining, target)
        chunk = remaining[:cut].strip()
        chunks.append(chunk)
        remaining = remaining[cut:].strip()
    chunks.append(remaining)
    return chunks


def _timed_lines(
    text: str,
    start: float,
    end: float,
    speaker_id: str = "",
    split: bool = True,
    words: list[dict[str, Any]] | None = None,
) -> Iterator[tuple[float, float, str, str]]:
    chunks = _split_text(text) if split else [_clean(text)]
    if not chunks:
        return
    timed_parts = partition_words(chunks, words)
    if (timed_parts is None or any(part[-1]["end"] <= part[0]["start"] for part in timed_parts)) and validated_words(text, words):
        # A display limit can cut through an indivisible spoken word (URLs or
        # Chinese tokens). Keep its acoustic interval instead of estimating a
        # new boundary inside the word.
        chunks = [_clean(text)]
        timed_parts = partition_words(chunks, words)
    if timed_parts and all(part[-1]["end"] > part[0]["start"] for part in timed_parts):
        for chunk, part in zip(chunks, timed_parts):
            yield part[0]["start"], part[-1]["end"], chunk, speaker_id
        return
    start = max(0.0, float(start or 0))
    end = float(end if end is not None else start)
    if end <= start:
        end = start + max(0.8, len(_clean(text)) * 0.12)

    total_chars = sum(len(chunk) for chunk in chunks) or len(chunks)
    span = end - start
    cursor = start
    for index, chunk in enumerate(chunks):
        if index == len(chunks) - 1:
            chunk_end = end
        else:
            chunk_end = cursor + span * len(chunk) / total_chars
        if chunk_end <= cursor:
            chunk_end = cursor + 0.2
        yield cursor, chunk_end, chunk, speaker_id
        cursor = chunk_end


def _audio_duration(job: dict[str, Any]) -> float | None:
    try:
        duration = float((job.get("audio") or {}).get("duration") or 0)
    except (TypeError, ValueError, OverflowError):
        return None
    return duration if duration > 0 else None


def _bounded_times(
    start: Any,
    end: Any,
    duration: float | None,
) -> tuple[float, float] | None:
    start_value = max(0.0, float(start or 0))
    end_value = max(start_value, float(end if end is not None else start_value))
    if duration is not None:
        if start_value >= duration:
            return None
        end_value = min(end_value, duration)
    if end_value <= start_value:
        return None
    return start_value, end_value


def subtitle_source_segments(job: dict[str, Any]) -> list[dict[str, Any]]:
    """A bounded copy of the source, preserving valid acoustic word data."""
    duration = _audio_duration(job)
    for source in (job.get("segments") or [], job.get("paragraphs") or []):
        result = []
        for item in sorted(source, key=lambda item: float(item.get("start") or 0)):
            times = _bounded_times(item.get("start"), item.get("end"), duration)
            text = _clean(item.get("text"))
            if times is None or not text:
                continue
            segment = {**item, "start": times[0], "end": times[1], "text": text}
            words = validated_words(text, item.get("words"), start=times[0], end=times[1])
            if words:
                segment.update(words=words, start=words[0]["start"], end=words[-1]["end"])
            else:
                segment.pop("words", None)
            result.append(segment)
        if result:
            return result
    return []


def lines_from_segments(segments: list[dict[str, Any]], *, split: bool = True):
    return [line for segment in segments for line in _timed_lines(
        segment["text"], segment["start"], segment["end"],
        str(segment.get("speaker_id") or ""), split=split, words=segment.get("words"),
    )]


def subtitle_lines(
    job: dict[str, Any], *, split: bool = True,
) -> list[tuple[float, float, str, str]]:
    return lines_from_segments(subtitle_source_segments(job), split=split)


def _timestamp(seconds: float, separator: str) -> str:
    milliseconds = int(round(max(0.0, float(seconds)) * 1000))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}{separator}{millis:03d}"


def _speaker_name(job: dict[str, Any], speaker_id: str) -> str:
    for speaker in job.get("speakers") or []:
        if speaker.get("id") == speaker_id:
            return str(speaker.get("name") or "").strip()
    return ""


def _trim_repeated_hallucination_tail(
    lines: list[tuple[float, float, str, str]],
) -> list[tuple[float, float, str, str]]:
    """Drop a trailing run of identical short Whisper hallucinations.

    Silent audio at the end of a recording is often decoded as repeated
    ``you``/``thank you`` fragments.  Removing a run of at least three
    identical short cues avoids exporting those phantom subtitles without
    touching normal one-off repetitions.
    """
    if len(lines) < 3:
        return lines
    last_text = str(lines[-1][2]).split("\n", 1)[0]
    key = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", last_text.lower())
    if not key or len(key) > 12:
        return lines
    count = 0
    for line in reversed(lines):
        first = str(line[2]).split("\n", 1)[0]
        candidate = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", first.lower())
        if candidate != key:
            break
        count += 1
    return lines[:-count] if count >= 3 else lines


def export_subtitle_segments(job: dict[str, Any]) -> list[dict[str, Any]]:
    segments = subtitle_source_segments(job)
    try:
        cutoff = audio_activity_end(job_dir(job.get("id")) / "audio.wav")
    except ValueError:
        cutoff = None
    if cutoff is not None:
        result = []
        for segment in segments:
            if segment["start"] >= cutoff:
                continue
            segment["end"] = min(segment["end"], cutoff)
            if segment.get("words") and segment["words"][-1]["end"] > cutoff:
                segment.pop("words")
            result.append(segment)
        return result
    kept = _trim_repeated_hallucination_tail(lines_from_segments(segments, split=False))
    return segments[:len(kept)]


def export_subtitle_lines(
    job: dict[str, Any], *, split: bool = True,
) -> list[tuple[float, float, str, str]]:
    return lines_from_segments(export_subtitle_segments(job), split=split)


def split_bilingual_lines(
    lines: list[tuple[float, float, str, str]],
) -> tuple[
    list[tuple[float, float, str, str]],
    list[tuple[float, float, str, str]],
]:
    """Split the same cue plan into original and translated subtitle tracks."""
    original: list[tuple[float, float, str, str]] = []
    translated: list[tuple[float, float, str, str]] = []
    for start, end, text, speaker_id in lines:
        rows = str(text or "").split("\n")
        original_text = rows[0].strip()
        if original_text:
            original.append((start, end, original_text, speaker_id))
        translation_text = "\n".join(
            row.strip() for row in rows[1:] if row.strip()
        ).strip()
        if translation_text:
            translated.append((start, end, translation_text, speaker_id))
    return original, translated


def render_srt(
    job: dict[str, Any],
    include_speakers: bool = False,
    lines: list[tuple[float, float, str, str]] | None = None,
) -> str:
    if lines is None:
        lines = export_subtitle_lines(job)
    output: list[str] = []
    index = 1
    for start, end, text, speaker_id in lines:
        text = _clean_multiline(text)
        if not text:
            continue
        if include_speakers:
            name = _speaker_name(job, speaker_id)
            if name:
                text = f"{name}: {text}"
        output.extend(
            [
                str(index),
                f"{_timestamp(start, ',')} --> {_timestamp(end, ',')}",
                text,
                "",
            ]
        )
        index += 1
    return "\n".join(output).strip() + ("\n" if output else "")


def render_vtt(
    job: dict[str, Any],
    include_speakers: bool = False,
    lines: list[tuple[float, float, str, str]] | None = None,
) -> str:
    if lines is None:
        lines = export_subtitle_lines(job)
    output: list[str] = ["WEBVTT", ""]
    for start, end, text, speaker_id in lines:
        text = _clean_multiline(text)
        if not text:
            continue
        if include_speakers:
            name = _speaker_name(job, speaker_id)
            if name:
                text = f"<v {name}>{text}</v>"
        output.extend(
            [
                f"{_timestamp(start, '.')} --> {_timestamp(end, '.')}",
                text,
                "",
            ]
        )
    return "\n".join(output).strip() + "\n"


def sync_subtitle_segments(
    job: dict[str, Any],
    paragraph_ids: list[str] | None = None,
) -> None:
    """Keep subtitle segment text in sync after transcript edits."""
    segments = job.get("segments") or []
    if not segments:
        return
    selected = set(paragraph_ids) if paragraph_ids is not None else None

    for paragraph in job.get("paragraphs") or []:
        paragraph_id = str(paragraph.get("id") or "")
        if selected is not None and paragraph_id not in selected:
            continue

        indices = paragraph.get("segment_indices")
        if isinstance(indices, list) and indices:
            group = [
                segments[index]
                for index in indices
                if isinstance(index, int) and 0 <= index < len(segments)
            ]
        else:
            start = float(paragraph.get("start") or 0)
            end = float(paragraph.get("end") or start)
            group = [
                segment
                for segment in segments
                if start - _EPSILON <= float(segment.get("start") or 0) <= end + _EPSILON
            ]
        if not group:
            continue

        text = _clean(paragraph.get("text"))
        if not text:
            for segment in group:
                segment["text"] = ""
        elif len(group) == 1:
            group[0]["text"] = text
        else:
            previous = [_clean(segment.get("text")) for segment in group]
            cuts = text_boundaries(text, previous)
            if cuts:
                chunks = [text[left:right].strip() for left, right in zip(cuts, cuts[1:])]
            else:
                chunks = _split_by_weights(text, [max(1, len(part)) for part in previous])
            for segment, chunk in zip(group, chunks):
                segment["text"] = chunk

        for segment in group:
            if not validated_words(segment["text"], segment.get("words")):
                segment.pop("words", None)

        speaker_id = str(paragraph.get("speaker_id") or "")
        if speaker_id:
            for segment in group:
                segment["speaker_id"] = speaker_id
