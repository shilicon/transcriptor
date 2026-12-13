from __future__ import annotations

import copy
import math
import struct
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import Mock, patch

from app.audio_activity import audio_activity_end
from app.subtitles import export_subtitle_lines, render_srt, render_vtt
from app.transcribe import transcribe
from tests.support import isolated_jobs_dir, make_job


def write_audio(path: Path, levels: list[int], channels: int = 1):
    rate = 1000
    samples = [int(level * math.sin(i * math.pi / 4))
               for level in levels for i in range(rate) for _ in range(channels)]
    with wave.open(str(path), "wb") as audio:
        audio.setparams((channels, 2, rate, 0, "NONE", "not compressed"))
        audio.writeframes(struct.pack(f"<{len(samples)}h", *samples))


class AudioActivityTests(unittest.TestCase):
    def test_cutoff_has_padding_and_reads_both_stereo_channels(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "audio.wav"
            write_audio(path, [1000, 0, 0], channels=2)
            self.assertAlmostEqual(audio_activity_end(path), 1.15, places=2)

    def test_very_quiet_audio_and_short_final_pause_are_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "audio.wav"
            write_audio(path, [0, 0, 3])
            self.assertEqual(audio_activity_end(path), 3.0)

    def test_missing_corrupt_and_silent_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "audio.wav"
            self.assertIsNone(audio_activity_end(path))
            path.write_text("not a wav")
            self.assertIsNone(audio_activity_end(path))
            write_audio(path, [0, 0])
            self.assertEqual(audio_activity_end(path), 0)
            # Replacing the audio must invalidate the cached cutoff.
            write_audio(path, [1000, 1000, 1000])
            self.assertEqual(audio_activity_end(path), 3)

    def test_export_removes_mixed_silent_tail_and_keeps_recorded_repetitions(self):
        with isolated_jobs_dir() as (_, jobs):
            job = make_job("silent-tail")
            folder = jobs / job["id"]
            folder.mkdir()
            write_audio(folder / "audio.wav", [1000] * 4 + [0] * 4)
            job["audio"]["duration"] = 8
            texts = ["Real ending.", "you", "you", "you", "you", "you", "you", "Thank you."]
            job["segments"] = [
                {"start": i + 0.2, "end": i + 0.9, "text": text, "speaker_id": "S1"}
                for i, text in enumerate(texts)
            ]
            job["paragraphs"] = [
                {"id": f"p{i}", "start": s["start"], "end": s["end"],
                 "text": s["text"], "speaker_id": "S1", "segment_indices": [i]}
                for i, s in enumerate(job["segments"])
            ]
            job["translations"] = {"Chinese": {"texts": {
                f"p{i}": f"译文{i}" for i in range(len(texts))
            }}}
            original = copy.deepcopy(job)
            for split in (True, False):
                lines = export_subtitle_lines(job, split=split)
                self.assertEqual(len(lines), 4)
                self.assertEqual([line[2].split("\n")[0] for line in lines], texts[:4])
                self.assertNotIn("译文", "".join(line[2] for line in lines))
            for renderer in (render_srt, render_vtt):
                result = renderer(job)
                self.assertEqual(result.count("-->"), 4)
                self.assertNotIn("Thank you", result)
                self.assertNotIn("译文4", result)
            self.assertEqual(job, original)

    def test_internal_silence_does_not_remove_later_speech(self):
        with isolated_jobs_dir() as (_, jobs):
            job = make_job("internal-pause")
            folder = jobs / job["id"]
            folder.mkdir()
            write_audio(folder / "audio.wav", [1000, 0, 0, 1000])
            job["segments"] = [
                {"start": 0, "end": 1, "text": "First."},
                {"start": 3, "end": 4, "text": "Last."},
            ]
            self.assertEqual(len(export_subtitle_lines(job)), 2)

    def test_new_transcription_filters_audio_backed_tail_before_paragraphs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "audio.wav"
            write_audio(path, [1000, 0, 0, 0])
            result = {"segments": [
                {"start": 0, "end": 1, "text": "Real speech.", "words": [
                    {"word": "Real", "start": 0, "end": .4},
                    {"word": " speech.", "start": .4, "end": 1},
                ]},
                {"start": 2, "end": 3, "text": "you", "no_speech_prob": 0},
                {"start": 3, "end": 5, "text": "Thank you.", "no_speech_prob": 0},
            ]}
            whisper = Mock()
            whisper.transcribe.return_value = result
            with patch.dict("sys.modules", {"mlx_whisper": whisper}), patch(
                "app.transcribe.model_path", return_value=Path(tmp)
            ):
                segments = transcribe(path, "test")
            self.assertEqual([s["text"] for s in segments], ["Real speech."])
            self.assertTrue(whisper.transcribe.call_args.kwargs["word_timestamps"])
            self.assertEqual(segments[0]["words"], result["segments"][0]["words"])


if __name__ == "__main__":
    unittest.main()
