"""Conservative PCM evidence for phantom text in a digitally silent tail."""
from __future__ import annotations

import sys
import wave
from array import array
from functools import lru_cache
from pathlib import Path


def audio_activity_end(path: Path) -> float | None:
    """Return an audio-backed cutoff, or None when the WAV is unavailable.

    This is deliberately not a speech detector: even very quiet recorded sound
    is retained. Only a tail of at least one second at PCM zero (±1 quantization
    unit) is excluded, with 150 ms of padding after the last active sample.
    """
    try:
        stat = path.stat()
        return _activity_end(str(path), stat.st_mtime_ns, stat.st_size)
    except (OSError, EOFError, ValueError, wave.Error):
        return None


@lru_cache(maxsize=32)
def _activity_end(path: str, modified: int, size: int) -> float | None:
    with wave.open(path, "rb") as audio:
        if audio.getsampwidth() != 2 or audio.getcomptype() != "NONE":
            return None
        rate, channels = audio.getframerate(), audio.getnchannels()
        total = cursor = audio.getnframes()
        duration = total / rate
        while cursor > 0:
            start = max(0, cursor - rate)
            audio.setpos(start)
            samples = array("h", audio.readframes(cursor - start))
            if sys.byteorder != "little":
                samples.byteswap()
            if len(samples) != (cursor - start) * channels:
                return None
            if max(samples, default=0) > 1 or min(samples, default=0) < -1:
                for index in range(len(samples) - 1, -1, -1):
                    if abs(samples[index]) > 1:
                        end = (start + index // channels + 1) / rate
                        return min(duration, end + 0.15) if duration - end >= 1 else duration
            cursor = start
        return 0.0
