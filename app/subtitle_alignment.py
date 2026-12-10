"""Local, cached acoustic alignment for old or edited subtitle sources."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import selectors
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator

from .config import BASE_DIR, WHISPER_MODELS
from .subtitles import export_subtitle_segments
from .transcribe import model_path
from .utils import is_job_deleted, job_dir, job_lock
from .word_timing import audio_identity, validated_words

_MODEL_LOCK = threading.Lock()
_VERSION = 1
_CACHE_NAME = "subtitle-word-timing.json"


class AlignmentError(RuntimeError):
    pass


def _batches(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    batches = []
    start = 0
    while start < len(segments):
        end = start + 1
        while (end < len(segments)
               and segments[end]["end"] - segments[start]["start"] <= 22
               and sum(len(s["text"]) for s in segments[start:end + 1]) <= 1000):
            end += 1
        # Include neighbouring text as well as audio. This prevents repeated
        # words at window edges from being matched to the wrong occurrence.
        first, last = start, end
        if first and segments[last - 1]["end"] - segments[first - 1]["start"] <= 28:
            first -= 1
        if last < len(segments) and segments[last]["end"] - segments[first]["start"] <= 28:
            last += 1
        items = [{key: segment[key] for key in ("text", "start", "end")}
                 for segment in segments[first:last]]
        batches.append({"items": items, "core": [start - first, end - first],
                        "indices": list(range(start, end))})
        start = end
    return batches


def _key(batch: dict, identity: dict, model: str, language: str) -> str:
    value = [_VERSION, identity, model, language, batch["items"], batch["core"]]
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _read_cache(folder: Path) -> dict:
    try:
        value = json.loads((folder / _CACHE_NAME).read_text())
        return value["batches"] if value.get("version") == _VERSION and isinstance(value.get("batches"), dict) else {}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def _save_cache(job_id: str, cache: dict, audio: Path, identity: dict) -> None:
    # Never touch job.json: export's existing snapshot check must still detect
    # concurrent edits. Share deletion's lock and never recreate a job folder.
    with job_lock(job_id):
        folder = job_dir(job_id)
        if is_job_deleted(job_id) or not folder.is_dir() or audio_identity(audio) != identity:
            raise AlignmentError("任务或音频已发生变化，请重新导出。")
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=folder, prefix=".word-timing-", delete=False) as handle:
                temporary = Path(handle.name)
                json.dump({"version": _VERSION, "batches": cache}, handle, ensure_ascii=False)
            temporary.replace(folder / _CACHE_NAME)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def _run_worker(request: dict, deadline: float, job_id: str) -> Iterator[dict]:
    """One model load per export; kill a stuck/crashed model without the server."""
    with tempfile.TemporaryFile(mode="w+b") as source, tempfile.TemporaryFile() as errors:
        source.write(json.dumps(request, ensure_ascii=False).encode())
        source.seek(0)
        process = subprocess.Popen(
            [sys.executable, "-m", "app.subtitle_alignment_worker"], cwd=BASE_DIR,
            stdin=source, stdout=subprocess.PIPE, stderr=errors, bufsize=0,
        )
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                buffer = b""
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise AlignmentError("本次时间对齐超时，已完成的部分已缓存，请重新导出。")
                    if is_job_deleted(job_id):
                        raise AlignmentError("任务已删除。")
                    if not selector.select(min(remaining, 0.5)):
                        continue
                    data = os.read(process.stdout.fileno(), 65536)
                    if not data:
                        break
                    buffer += data
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                        try:
                            yield json.loads(line)
                        except (ValueError, UnicodeError) as exc:
                            raise AlignmentError("本地时间对齐返回了无效结果。") from exc
            if process.wait(timeout=max(0.01, deadline - time.monotonic())) != 0:
                raise AlignmentError("本地语音模型未能完成时间对齐，请重试。")
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            process.stdout.close()


def _apply_batch(segments: list[dict], batch: dict, value: Any) -> bool:
    if not isinstance(value, list) or len(value) != len(batch["indices"]):
        return False
    checked = []
    window_start = max(0, batch["items"][0]["start"] - 0.5)
    window_end = batch["items"][-1]["end"] + 0.5
    previous = window_start
    for index, words in zip(batch["indices"], value):
        valid = validated_words(segments[index]["text"], words)
        if (not valid or valid[0]["start"] < previous - 0.001
                or valid[-1]["end"] > window_end + 0.02):
            return False
        checked.append(valid)
        previous = valid[-1]["end"]
    for index, words in zip(batch["indices"], checked):
        # Preserve a valid native transcription's anchors when nearby edits
        # require another part of the same window to be aligned.
        if not segments[index].get("words"):
            segments[index]["words"] = words
    return True


def prepare_subtitle_timing(
    job: dict[str, Any], *, deadline: float,
    on_progress: Callable[[str], None] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return an export-only snapshot and explicit timing status, even on failure."""
    aligned = copy.deepcopy(job)
    job_id = job["id"]
    audio = job_dir(job_id) / "audio.wav"
    identity = audio_identity(audio)
    if not identity or job.get("word_timing_audio") != identity:
        for segment in aligned.get("segments") or []:
            segment.pop("words", None)
    segments = export_subtitle_segments(aligned)
    aligned["segments"] = segments
    failure = ""
    if on_progress:
        on_progress("aligning_audio")
    missing = [segment for segment in segments if not segment.get("words")]
    try:
        if missing:
            if not identity:
                raise AlignmentError("找不到本地音频。")
            budget = min(deadline, time.monotonic() + 210)
            if not _MODEL_LOCK.acquire(timeout=max(0, budget - time.monotonic())):
                raise AlignmentError("语音模型正忙，请稍后重试。")
            try:
                settings = job.get("settings") or {}
                model_key = settings.get("model") or "large-v3"
                model = str(WHISPER_MODELS[model_key])
                language = settings.get("language") or "auto"
                batches = _batches(segments)
                cache = _read_cache(job_dir(job_id))
                used_cache = {}
                pending = []
                for batch in batches:
                    key = _key(batch, identity, model, language)
                    batch["key"] = key
                    if all(segments[index].get("words") for index in batch["indices"]):
                        continue
                    if _apply_batch(segments, batch, cache.get(key)):
                        used_cache[key] = cache[key]
                    else:
                        pending.append(batch)
                request = {"audio": str(audio), "model": model, "language": language, "batches": pending}
                if pending:
                    model_path(model_key)
                    # Keep previous valid batches if a later batch fails or times out.
                    used_cache.update({b["key"]: cache[b["key"]] for b in batches if b["key"] in cache})
                    seen = set()
                    for result in _run_worker(request, budget, job_id):
                        index = result.get("index")
                        if not isinstance(index, int) or index not in range(len(pending)) or index in seen:
                            raise AlignmentError("时间对齐批次不完整。")
                        seen.add(index)
                        batch = pending[index]
                        if result.get("error") or not _apply_batch(segments, batch, result.get("words")):
                            failure = "部分语音未能可靠地匹配原文。"
                            continue
                        used_cache[batch["key"]] = result["words"]
                        _save_cache(job_id, used_cache, audio, identity)
                    if len(seen) != len(pending):
                        raise AlignmentError("时间对齐未完成，请重新导出。")
            finally:
                _MODEL_LOCK.release()
    except Exception as exc:
        failure = str(exc) if isinstance(exc, AlignmentError) else "本地时间对齐暂时不可用，请重试。"

    if audio_identity(audio) != identity:
        for segment in segments:
            segment.pop("words", None)
        failure = "音频在对齐期间有更新，请重新导出。"

    # Never reuse independently aligned windows if they disagree on ordering.
    previous = 0.0
    previous_segment = None
    for segment in segments:
        words = segment.get("words")
        if words:
            if words[0]["start"] < previous - 0.001:
                # Adjacent windows can disagree by a few attention frames.
                # Use the next word's acoustic onset as their shared boundary,
                # trimming only the preceding word's tail, never moving speech
                # earlier or redistributing time across the sentence.
                tail = previous_segment["words"][-1] if previous_segment else None
                boundary = words[0]["start"]
                if tail and previous - boundary <= 0.2 and tail["start"] < boundary:
                    tail["end"] = boundary
                    previous_segment["end"] = boundary
                else:
                    segment.pop("words")
                    failure = "部分时间边界未通过校验。"
                    continue
            segment.update(start=words[0]["start"], end=words[-1]["end"])
            previous = words[-1]["end"]
            previous_segment = segment
    count = sum(bool(segment.get("words")) for segment in segments)
    complete = count == len(segments) and not failure
    return aligned, {"complete": complete, "aligned_segments": count, "total_segments": len(segments),
                     "timing": "acoustic" if complete else "mixed" if count else "estimated",
                     "message": "" if complete else "字幕时间对齐未完成。" + failure
                     + " 部分字幕仍使用估算时间，可能提前或延后；建议重试，或确认继续导出。"}
