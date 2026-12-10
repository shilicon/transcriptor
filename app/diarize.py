from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Callable

import numpy as np

ProgressFn = Callable[[str, float], None]

_encoder = None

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
    num_speakers = max(1, min(4, int(num_speakers)))
    if num_speakers == 1 or len(segments) <= 1:
        return [0] * len(segments), 1

    if progress:
        progress("正在提取说话人声纹", 62)

    import soundfile as sf
    from resemblyzer import preprocess_wav
    from sklearn.cluster import KMeans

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
            if len(clip) < int(sample_rate * 0.4):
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
        if duration < 0.8:
            continue
        emb = embed_clip(float(segment["start"]), float(segment["end"]))
        if emb is None:
            continue
        embeddings.append(emb)
        valid_indices.append(idx)

    if len(embeddings) < num_speakers:
        return [0] * len(segments), 1

    matrix = np.vstack(embeddings)
    n_clusters = min(num_speakers, len(matrix))
    if n_clusters == 1:
        return [0] * len(segments), 1

    if progress:
        progress("正在聚类说话人", 70)

    try:
        model = KMeans(n_clusters=n_clusters, random_state=0, n_init=20)
        labels = model.fit_predict(matrix)
    except Exception:
        return [0] * len(segments), 1

    result = [0] * len(segments)
    for idx, label in zip(valid_indices, labels):
        result[idx] = int(label)

    # Preserve the existing fallback for fragments too short to embed. These
    # can be genuine interjections: do not absorb them into a preceding turn
    # merely because that turn ends nearby.
    if valid_indices:
        valid_set = set(valid_indices)
        starts = np.array([float(segments[i]["start"]) for i in valid_indices])
        for idx, segment in enumerate(segments):
            if idx in valid_set:
                continue
            nearest = int(np.argmin(np.abs(starts - float(segment["start"]))))
            result[idx] = result[valid_indices[nearest]]

    if progress:
        progress("正在核验短句说话人", 76)
    centres = model.cluster_centers_
    centres = centres / np.maximum(np.linalg.norm(centres, axis=1, keepdims=True), 1e-8)
    scores = np.full((len(segments), n_clusters), np.nan)
    scores[valid_indices] = matrix @ centres.T
    result = _refine_short_turns(segments, result, scores, centres, embed_clip)

    # Assign display names after refinement so a weak fragment cannot decide
    # which real voice is called speaker 1.
    order = list(dict.fromkeys(result))
    remap = {old: new for new, old in enumerate(order)}
    return [remap[label] for label in result], len(order)
