"""Recover word timing for completed legacy jobs, without changing job.json."""
from __future__ import annotations

import argparse
import json
import os
import re
import tempfile

from .config import DEFAULT_WHISPER_MODEL
from .word_timing import segment_words as validated_words
from .transcribe import model_path
from .utils import job_dir, load_job


def align(job: dict, segments: list[dict]) -> list[list[dict]]:
    import mlx.core as mx
    import soundfile as sf
    from mlx_whisper.audio import HOP_LENGTH, N_FRAMES, N_SAMPLES, SAMPLE_RATE, log_mel_spectrogram
    from mlx_whisper.timing import add_word_timestamps
    from mlx_whisper.tokenizer import get_tokenizer
    from mlx_whisper.transcribe import ModelHolder

    settings = job.get("settings") or {}
    path = model_path(settings.get("model") or DEFAULT_WHISPER_MODEL)
    model = ModelHolder.get_model(str(path), mx.float16)
    language = settings.get("language")
    if not language or language == "auto":
        sample = " ".join(s["text"] for s in segments[:30])
        language = "zh" if re.search(r"[\u3400-\u9fff]", sample) else "en"
    tokenizer = get_tokenizer(model.is_multilingual, num_languages=model.num_languages,
                              language=language, task="transcribe")

    results = []
    with sf.SoundFile(job_dir(job["id"]) / "audio.wav") as audio:
        if audio.samplerate != SAMPLE_RATE or audio.channels != 1:
            raise ValueError("音轨应为 16 kHz 单声道")
        # Feed known text to the alignment pass, bypassing decoding entirely.
        i = 0
        while i < len(segments):
            seek = max(0, int((segments[i]["start"] - 0.3) * SAMPLE_RATE / HOP_LENGTH))
            offset = seek * HOP_LENGTH / SAMPLE_RATE
            group = []
            token_count = 0
            while i < len(segments):
                segment = segments[i]
                tokens = tokenizer.encode(" " + segment["text"].strip(), disallowed_special=())
                if segment["end"] - offset > 29.7 or token_count + len(tokens) > 400:
                    break
                group.append(dict(segment, seek=seek, tokens=tokens))
                token_count += len(tokens)
                i += 1
            if not group:
                results.append([])
                i += 1
                continue
            audio.seek(min(len(audio), seek * HOP_LENGTH))
            samples = audio.read(min(N_SAMPLES, int((group[-1]["end"] - offset + .3) * SAMPLE_RATE)),
                                 dtype="float32")
            if len(samples) < 1600:
                results.extend([] for _ in group)
                continue
            mel = log_mel_spectrogram(samples, n_mels=model.dims.n_mels, padding=N_SAMPLES)
            add_word_timestamps(segments=group, model=model, tokenizer=tokenizer,
                                mel=mel[:N_FRAMES].astype(mx.float16),
                                num_frames=len(samples) // HOP_LENGTH, last_speech_timestamp=offset)
            for original, aligned in zip(segments[i - len(group):i], group):
                words = validated_words(dict(original, words=aligned.get("words")))
                if not words and len(group) > 1:
                    # A noisy boundary may pull attention into a neighbouring
                    # chunk. Retry just this clip with the already-loaded model.
                    words = align(job, [original])[0]
                results.append([{k: w[k] for k in ("word", "start", "end")} for w in words])
    return results


def backfill(job_id: str) -> None:
    job = load_job(job_id)
    if not job or job["status"] != "done" or not job["raw_segments"]:
        raise ValueError("需要已完成且保留原始识别片段的任务")
    path = job_dir(job_id) / "playback.json"
    if path.exists() or all(validated_words(s) for s in job["raw_segments"]):
        print(f"{job_id} 已有逐词时间，跳过")
        return
    words = align(job, job["raw_segments"])
    if not any(words):
        raise ValueError("未获得可用的逐词时间")
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent) as temp:
        json.dump(words, temp, ensure_ascii=False, allow_nan=False)
        temp.flush()
        os.link(temp.name, path)
    print(f"{job_id} 已对齐 {sum(bool(row) for row in words)}/{len(words)} 个片段", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("jobs", nargs="+")
    for job_id in parser.parse_args().jobs:
        backfill(job_id)
