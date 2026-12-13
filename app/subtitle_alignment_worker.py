"""Isolated local MLX worker. Input and output are private JSON pipes."""
from __future__ import annotations

import json
import sys
from pathlib import Path


def run(request: dict) -> None:
    # load_model otherwise accepts a repository name and may download it.
    model_path = Path(request["model"])
    if not all((model_path / file).is_file() for file in ("config.json", "weights.npz")):
        raise RuntimeError("Local model is missing")
    import mlx.core as mx
    import soundfile as sf
    from mlx_whisper.audio import HOP_LENGTH, N_FRAMES, N_SAMPLES, log_mel_spectrogram, pad_or_trim
    from mlx_whisper.load_models import load_model
    from mlx_whisper.tokenizer import get_tokenizer
    from mlx_whisper.timing import find_alignment
    from .word_timing import partition_words, validated_words

    model = load_model(str(model_path), dtype=mx.float16)
    language = request.get("language")
    if language == "auto":
        # The ASR language is not stored in older jobs. Detect it acoustically
        # once, using the first window, instead of guessing from spelling.
        language = None
    tokenizer = None
    with sf.SoundFile(request["audio"]) as stream:
        if stream.samplerate != 16000 or stream.channels != 1:
            raise RuntimeError("Expected mono 16 kHz audio")
        duration = len(stream) / 16000
        if request.get("cutoff") is not None:
            duration = min(duration, request["cutoff"])

        def align(items: list[dict], padding: float = 0.5) -> list[list[dict]]:
            nonlocal language, tokenizer
            start = max(0, items[0]["start"] - padding)
            end = min(duration, items[-1]["end"] + padding)
            if not 0 < end - start <= 30:
                raise ValueError("Alignment window exceeds 30 seconds")
            stream.seek(round(start * 16000))
            audio = stream.read(round((end - start) * 16000), dtype="float32")
            mel = log_mel_spectrogram(audio, n_mels=model.dims.n_mels, padding=N_SAMPLES)
            mel = pad_or_trim(mel, N_FRAMES, axis=-2).astype(mx.float16)
            if tokenizer is None:
                if language is None:
                    from mlx_whisper.decoding import detect_language
                    _, probabilities = detect_language(model, mel)
                    language = max(probabilities, key=probabilities.get)
                tokenizer = get_tokenizer(model.is_multilingual, num_languages=model.num_languages,
                                          language=language, task="transcribe")
            tokens = tokenizer.encode(" " + " ".join(item["text"] for item in items), disallowed_special=())
            if len(tokens) > model.dims.n_text_ctx - 8:
                raise ValueError("Too much text in alignment window")
            alignment = find_alignment(model, tokenizer, tokens, mel, len(audio) // HOP_LENGTH)
            words = [{"word": word.word, "start": round(start + float(word.start), 3),
                      "end": round(start + float(word.end), 3)} for word in alignment]
            parts = partition_words([item["text"] for item in items], words)
            if parts is None:
                raise ValueError("Incomplete word alignment")
            return parts

        for index, batch in enumerate(request["batches"]):
            items = batch["items"]
            first, last = batch["core"]
            core = items[first:last]
            try:
                try:
                    parts = align(items)[first:last]
                except ValueError:
                    parts = [None] * len(core)
                # Retry only missing words in the failed clip, without new
                # model loads or allowing context to bleed into its neighbours.
                for i, item in enumerate(core):
                    if not batch["needed"][i]:
                        parts[i] = None
                    elif not validated_words(item["text"], parts[i]):
                        parts[i] = align([item], padding=0)[0]
                print(json.dumps({"index": index, "words": parts}, ensure_ascii=False), flush=True)
            except Exception:
                print(json.dumps({"index": index, "error": "alignment_failed"}), flush=True)


if __name__ == "__main__":
    run(json.load(sys.stdin))
