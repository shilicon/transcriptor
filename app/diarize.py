from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Callable

import numpy as np

from .word_timing import segment_words as _validated_words, text_boundaries

ProgressFn = Callable[[str, float], None]

_encoder = None

# Cosine margins are evidence gaps, not calibrated probabilities. Only repair
# brief, ambiguous islands bracketed by two confident turns of the same voice.
_MIN_ANCHOR_MARGIN = 0.10
_MAX_ISLAND_MARGIN = 0.06
_MAX_ISLAND_SECONDS = 3.0
_MAX_CONTEXT_GAP = 1.0


def _stabilize_labels(
    segments: list[dict[str, Any]],
    valid_indices: list[int],
    labels: np.ndarray,
    scores: np.ndarray,
) -> np.ndarray:
    result = labels.copy()
    # Examine original runs once, so a repair cannot justify another repair.
    boundaries = [0, *(np.flatnonzero(np.diff(labels)) + 1), len(labels)]
    for left, right in zip(boundaries, boundaries[1:]):
        if left == 0 or right == len(labels):
            continue
        neighbour = int(labels[left - 1])
        if neighbour != int(labels[right]):
            continue
        first, last = valid_indices[left], valid_indices[right - 1]
        before, after = valid_indices[left - 1], valid_indices[right]
        # Missing audio/evidence and long pauses must not become context votes.
        if valid_indices[left:right] != list(range(first, last + 1)):
            continue
        if before != first - 1 or after != last + 1:
            continue
        if float(segments[last]['end']) - float(segments[first]['start']) > _MAX_ISLAND_SECONDS:
            continue
        if any(gap < -0.05 or gap > _MAX_CONTEXT_GAP for gap in (
            float(segments[first]['start']) - float(segments[before]['end']),
            float(segments[after]['start']) - float(segments[last]['end']),
        )):
            continue
        def margin(row: int, speaker: int) -> float:
            return float(scores[row, speaker] - np.max(np.delete(scores[row], speaker)))

        if any(margin(row, neighbour) < _MIN_ANCHOR_MARGIN for row in (left - 1, right)):
            continue
        island = scores[left:right]
        # The contextual voice must be acoustically plausible for EVERY part.
        if np.any(island[:, neighbour] < 0.55):
            continue
        if np.any(np.max(island, axis=1) - island[:, neighbour] > _MAX_ISLAND_MARGIN):
            continue
        result[left:right] = neighbour
    return result


def _nearest_segment(segment: dict[str, Any], segments: list[dict[str, Any]], indices: list[int]) -> int:
    """Nearest interval, then centre; never use distance to starts alone."""
    start, end = float(segment['start']), float(segment['end'])
    def distance(index: int) -> tuple[float, float]:
        other = segments[index]
        a, b = float(other['start']), float(other['end'])
        overlap = max(0.0, min(end, b) - max(start, a))
        gap = max(0.0, a - end, start - b)
        return (gap - overlap, abs((start + end) - (a + b)))
    return min(indices, key=distance)


def _decode_word_labels(scores, words, default, before, after):
    """Small switch cost suppresses isolated noisy word windows, not real turns."""
    weights = np.array([min(.5, max(.1, w['end'] - w['start'])) for w in words])
    evidence = scores.copy()
    evidence[np.max(evidence, axis=1) < .60] = 0
    costs = -evidence * weights[:, None]
    switch = .06
    states = np.arange(scores.shape[1])
    cumulative = costs[0] + switch * (states != before)
    back = []
    for cost in costs[1:]:
        choices = cumulative[:, None] + switch * (states[:, None] != states[None, :])
        previous = choices.argmin(axis=0)
        back.append(previous)
        cumulative = cost + choices[previous, states]
    label = int(np.argmin(cumulative + switch * (states != after)))
    labels = [label]
    for previous in reversed(back):
        label = int(previous[label])
        labels.append(label)
    labels.reverse()
    # A new voice needs positive acoustic evidence somewhere in this chunk.
    for label in set(labels) - {default}:
        margin = scores[:, label] - np.max(np.delete(scores, label, axis=1), axis=1)
        if not np.any((scores[:, label] >= .65) & (margin >= .10)):
            labels = [default if x == label else x for x in labels]
    return labels


def _refine_turns(segments, labels, audio, sample_rate, profiles, encoder, uncertain):
    from resemblyzer import preprocess_wav

    def embedding(start, end):
        try:
            clip = audio[max(0, int(start * sample_rate)):min(len(audio), int(end * sample_rate))]
            if len(clip) < sample_rate * .3:
                return None
            clip = preprocess_wav(clip, source_sr=sample_rate)
            if len(clip) < 16000 * .3:
                return None
            emb = encoder.embed_utterance(clip)
            norm = np.linalg.norm(emb)
            if not np.isfinite(emb).all() or not np.isfinite(norm) or norm <= 1e-8:
                return None
            return emb / norm
        except Exception:
            return None

    # In a short recording a guest may have only one ASR chunk, itself mixed
    # with the host's trailing words. Refine that sparse prototype from its
    # most distinct 1.6 s windows rather than treating the whole chunk as pure.
    updated = profiles.copy()
    for speaker in range(len(profiles)):
        indices = [i for i, label in enumerate(labels) if label == speaker]
        if len(indices) >= 3:
            continue
        candidates = []
        for i in indices:
            segment = segments[i]
            if not _validated_words(segment) or segment['end'] - segment['start'] < 1.6:
                continue
            starts = [*np.arange(segment['start'], segment['end'] - 1.6, .8), segment['end'] - 1.6]
            for start in starts:
                emb = embedding(start, start + 1.6)
                if emb is None:
                    continue
                scores = emb @ profiles.T
                margin = float(scores[speaker] - np.max(np.delete(scores, speaker)))
                if scores[speaker] >= .65 and margin >= .12:
                    candidates.append((margin, emb))
        if len(candidates) >= 2:
            candidates.sort(key=lambda item: item[0], reverse=True)
            mean = np.mean([emb for _, emb in candidates[:2]], axis=0)
            updated[speaker] = mean / np.linalg.norm(mean)
    profiles = updated

    def score_clip(start, end):
        emb = embedding(start, end)
        return emb @ profiles.T if emb is not None else np.zeros(len(profiles))

    refined, result = [], []
    for index, (segment, default) in enumerate(zip(segments, labels)):
        before = labels[index - 1] if index else default
        after = labels[index + 1] if index + 1 < len(labels) else default
        words = _validated_words(segment)
        if not words or (before == default == after and index not in uncertain):
            refined.append(segment)
            result.append(default)
            continue
        scores = []
        for word in words:
            # Alignment can put a long silence at a word's start. Look near
            # its spoken end rather than embedding the middle of that silence.
            midpoint = word['end'] - min(.4, (word['end'] - word['start']) / 2)
            scores.append(score_clip(midpoint - .8, midpoint + .8))
        word_labels = _decode_word_labels(np.asarray(scores), words, default, before, after)
        runs = [0, *(i for i in range(1, len(words)) if word_labels[i] != word_labels[i - 1]), len(words)]
        for first, last in zip(runs, runs[1:]):
            if word_labels[first] == default or (first == 0 and last == len(words)):
                continue
            # A window at the very edge can mostly contain the next voice.
            # Do not turn a single word / sub-half-second tail into a new turn.
            if last - first < 2 or words[last - 1]['end'] - words[first]['start'] < .5:
                word_labels[first:last] = [default] * (last - first)
        breaks = [i for i in range(1, len(words)) if word_labels[i] != word_labels[i - 1]]
        # Centre windows straddle turns. Recheck nearby word boundaries using
        # separate audio on either side, including "What ..." / "Oh yeah ...".
        for n, boundary in enumerate(breaks):
            left, right = word_labels[boundary - 1], word_labels[boundary]
            low = breaks[n - 1] + 1 if n else 1
            high = breaks[n + 1] - 1 if n + 1 < len(breaks) else len(words) - 1
            candidates = sorted(range(max(low, boundary - 2), min(high, boundary + 2) + 1),
                                key=lambda candidate: abs(candidate - boundary))
            best, best_score = boundary, -float('inf')
            pauses = []
            for candidate in candidates:
                moved = range(min(candidate, boundary), max(candidate, boundary))
                old, new = (left, right) if candidate < boundary else (right, left)
                if any(scores[i][old] >= .65 and scores[i][old] - scores[i][new] >= .10 for i in moved):
                    continue
                when = (words[candidate - 1]['end'] + words[candidate]['start']) / 2
                a = score_clip(max(segment['start'] - .5, when - 2), when)
                b = score_clip(when, min(segment['end'] + .5, when + 2))
                if a[left] < .6 or b[right] < .6 or a[left] - a[right] < .05 or b[right] - b[left] < .05:
                    continue
                gap = max(0, words[candidate]['start'] - words[candidate - 1]['end'])
                value = float(a[left] - a[right] + b[right] - b[left]) + min(.5, gap) * .3
                if gap >= .08:
                    pauses.append((gap, value, candidate))
                if value > best_score + .03:
                    best, best_score = candidate, value
            # Near-equivalent acoustic cuts favour an actual pause, so a
            # reply's initial "Oh" is not left on the questioner's turn.
            for gap, value, candidate in sorted(pauses, reverse=True):
                if value >= best_score - .04:
                    best = candidate
                    break
            if best < boundary:
                word_labels[best:boundary] = [right] * (boundary - best)
            elif best > boundary:
                word_labels[boundary:best] = [left] * (best - boundary)
            breaks[n] = best
        starts = [0, *(i for i in range(1, len(words)) if word_labels[i] != word_labels[i - 1]), len(words)]
        if len(starts) == 2:
            refined.append(segment)
            result.append(word_labels[0])
            continue
        cuts = text_boundaries(segment["text"], [w["word"] for w in words])
        if cuts is None:
            refined.append(segment)
            result.append(default)
            continue
        pieces = []
        for first, last in zip(starts, starts[1:]):
            group = words[first:last]
            start = max(float(segment['start']), float(group[0]['start']))
            end = min(float(segment['end']), float(group[-1]['end']))
            if end <= start:
                pieces = []
                break
            pieces.append((dict(segment, start=start, end=end,
                                text=segment["text"][cuts[first]:cuts[last]].strip(), words=group), word_labels[first]))
        if not pieces:
            refined.append(segment)
            result.append(default)
        else:
            for piece, label in pieces:
                refined.append(piece)
                result.append(label)
    return refined, result

# Very short utterances can have unstable embeddings. Never use continuity
# alone to relabel one: require weak standalone evidence, strong neighbours,
# a continuing sentence, and a fresh acoustic check with preceding context.
SHORT_TURN_SECONDS = 1.6
UNCERTAIN_MARGIN = 0.08
CONFIDENT_MARGIN = 0.10
_SENTENCE_END = re.compile(r"[.!?。！？][\"'”’）)\]]*$")
_REPLY_START = re.compile(r"^(?:yes|yeah|yep|no|nope|right|okay|ok|sure|thanks|thank\s+you)\b|^[嗯对對好是不]", re.I)


def _refine_short_turns(
    segments: list[dict[str, Any]], labels: list[int], scores: np.ndarray,
    centres: np.ndarray, embed_clip: Callable[[float, float], np.ndarray | None],
) -> list[int]:
    result = labels.copy()
    if scores.shape[1] < 2:
        return result

    def confident(index: int, label: int) -> bool:
        row = scores[index]
        return bool(np.isfinite(row).all() and row[label] - np.max(np.delete(row, label)) >= CONFIDENT_MARGIN)

    for index in range(1, len(segments) - 1):
        previous, current, following = segments[index - 1:index + 2]
        expected = labels[index - 1]
        if labels[index] == expected or labels[index + 1] != expected:
            continue
        start, end = float(current["start"]), float(current["end"])
        if not 0 < end - start <= SHORT_TURN_SECONDS:
            continue
        # Only a contiguous tail with nearby corroboration, never across a
        # silence, overlap, or an explicit question/acknowledgement boundary.
        if not (-0.02 <= start - float(previous["end"]) <= 0.2
                and -0.02 <= float(following["start"]) - end <= 1.5):
            continue
        prior_text = str(previous.get("text") or "").strip()
        text = str(current.get("text") or "").strip()
        if (not prior_text or not text or _SENTENCE_END.search(prior_text)
                or _REPLY_START.search(text) or "?" in text or "？" in text):
            continue
        row = scores[index]
        if (not np.isfinite(row).all() or row[labels[index]] - row[expected] > UNCERTAIN_MARGIN
                or not confident(index - 1, expected) or not confident(index + 1, expected)):
            continue
        context_start = max(float(previous["start"]), end - 3.0)
        embedding = embed_clip(context_start, end)
        if embedding is None:
            continue
        contextual_scores = embedding @ centres.T
        if (contextual_scores[expected] >= 0.65
                and contextual_scores[expected] - np.max(np.delete(contextual_scores, expected)) >= CONFIDENT_MARGIN):
            result[index] = expected
    return result


def _get_encoder():
    global _encoder
    if _encoder is None:
        from resemblyzer import VoiceEncoder

        _encoder = VoiceEncoder("cpu")
    return _encoder


def diarize_segments(
    segments: list[dict[str, Any]],
    wav_path: Path,
    num_speakers: int,
    progress: ProgressFn | None = None,
) -> tuple[list[int], int]:
    """Return a speaker index for every segment, plus the number of speakers."""
    _, labels, count = _diarize(segments, wav_path, num_speakers, progress, split_turns=False)
    return labels, count


def diarize_turns(
    segments: list[dict[str, Any]],
    wav_path: Path,
    num_speakers: int,
    progress: ProgressFn | None = None,
) -> tuple[list[dict[str, Any]], list[int], int]:
    """Also split ASR chunks that contain a speaker change, using word timing."""
    return _diarize(segments, wav_path, num_speakers, progress, split_turns=True)


def _diarize(segments, wav_path, num_speakers, progress, *, split_turns):
    num_speakers = max(1, min(4, int(num_speakers)))
    if num_speakers == 1 or len(segments) <= 1:
        return segments, [0] * len(segments), 1

    if progress:
        progress("正在提取说话人声纹", 62)

    import soundfile as sf
    from resemblyzer import preprocess_wav
    from sklearn.cluster import KMeans

    # preprocess_wav resamples to Resemblyzer's fixed 16 kHz encoder rate.
    encoder_sample_rate = 16000

    audio, sample_rate = sf.read(str(wav_path), dtype="float32")
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    encoder = _get_encoder()

    def embed_clip(start_time: float, end_time: float) -> np.ndarray | None:
        start = max(0, int(start_time * sample_rate))
        end = min(len(audio), int(end_time * sample_rate))
        if end - start < int(sample_rate * 0.5):
            return None
        try:
            clip = preprocess_wav(audio[start:end], source_sr=sample_rate)
            # preprocess_wav always returns the encoder's 16 kHz sample rate.
            if len(clip) < int(encoder_sample_rate * 0.4):
                return None
            embedding = encoder.embed_utterance(clip)
        except Exception:
            return None
        norm = np.linalg.norm(embedding)
        return embedding / norm if np.isfinite(embedding).all() and norm > 1e-8 else None

    embeddings: list[np.ndarray] = []
    valid_indices: list[int] = []
    for idx, segment in enumerate(segments):
        duration = float(segment["end"]) - float(segment["start"])
        if duration < 0.8 - 1e-6:
            continue
        emb = embed_clip(float(segment["start"]), float(segment["end"]))
        if emb is None:
            continue
        embeddings.append(emb)
        valid_indices.append(idx)

    if len(embeddings) < num_speakers:
        return segments, [0] * len(segments), 1

    matrix = np.vstack(embeddings)
    n_clusters = min(num_speakers, len(matrix))
    if n_clusters == 1:
        return segments, [0] * len(segments), 1

    if progress:
        progress("正在聚类说话人", 70)

    try:
        model = KMeans(n_clusters=n_clusters, random_state=0, n_init=20)
        labels = model.fit_predict(matrix)
    except Exception:
        return segments, [0] * len(segments), 1

    centers = model.cluster_centers_
    centers = centers / np.maximum(np.linalg.norm(centers, axis=1, keepdims=True), 1e-8)
    labels = _stabilize_labels(segments, valid_indices, labels, matrix @ centers.T)

    result = [0] * len(segments)
    for idx, label in zip(valid_indices, labels):
        result[idx] = int(label)

    # Short/unvoiced segments have no reliable voice evidence. Use the nearest
    # interval, so the tail of a long answer is not attached to a later question.
    if valid_indices:
        valid_set = set(valid_indices)
        for idx, segment in enumerate(segments):
            if idx in valid_set:
                continue
            nearest = _nearest_segment(segment, segments, valid_indices)
            result[idx] = result[nearest]

    if progress:
        progress("正在核验短句说话人", 76)
    scores = np.full((len(segments), n_clusters), np.nan)
    scores[valid_indices] = matrix @ centers.T
    result = _refine_short_turns(segments, result, scores, centers, embed_clip)

    refined = segments
    if split_turns:
        if progress:
            progress("正在复核说话人交接", 75)
        margins = np.sort(scores, axis=1)[:, -1] - np.sort(scores, axis=1)[:, -2]
        uncertain = {idx for idx, margin in zip(valid_indices, margins) if margin < .10}
        uncertain.update(set(range(len(segments))) - set(valid_indices))
        refined, result = _refine_turns(
            segments, result, audio, sample_rate, centers, encoder, uncertain,
        )

    # Assign display names after refinement so a weak fragment cannot decide
    # which real voice is called speaker 1.
    order = list(dict.fromkeys(result))
    remap = {old: new for new, old in enumerate(order)}
    return refined, [remap[label] for label in result], len(order)
