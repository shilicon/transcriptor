from __future__ import annotations

import copy
import unittest
from unittest.mock import patch

from app import align_playback, main, pipeline
from app.playback import playback_map
from app.utils import job_dir, load_job, save_job
from support import isolated_jobs_dir, make_job


class PlaybackTests(unittest.TestCase):
    def setUp(self):
        self.job = make_job("playback", text="One two. Three!")
        self.job["raw_segments"][0]["words"] = [
            dict(word=" One", start=0.15, end=0.6),
            dict(word=" two.", start=1, end=1.4),
            dict(word=" Three!", start=6, end=7),
        ]

    def test_pipeline_retains_word_anchors_for_playback(self):
        with isolated_jobs_dir():
            job = make_job("alignment", "queued")
            save_job(job)
            (job_dir("alignment") / "input.wav").write_bytes(b"fixture")
            with (
                patch.object(pipeline, "probe_duration", return_value=10),
                patch.object(pipeline, "extract_audio"),
                patch.object(pipeline, "transcribe", return_value=self.job["raw_segments"]),
            ):
                pipeline.run_pipeline("alignment")
            stored = load_job("alignment")
            self.assertEqual(stored["status"], "done")
            self.assertEqual(stored["raw_segments"][0]["words"], self.job["raw_segments"][0]["words"])
            self.assertEqual([w for s in stored["segments"] for w in s["words"]],
                             self.job["raw_segments"][0]["words"])
            self.assertNotIn("playback", stored)
            detail = main.get_job("alignment")
            self.assertNotIn("raw_segments", detail)
            self.assertFalse(detail["playback"]["estimated"])
            self.assertEqual(detail["playback"]["rows"][0][2]["start"], 6)

    def test_split_and_corrected_text_stays_on_original_anchors(self):
        self.job["paragraphs"] = [
            dict(text="One TWO.", start=0, end=5),
            dict(text="🎙️ Three!", start=5, end=10),
        ]
        original = copy.deepcopy(self.job)
        first, second = playback_map(self.job)["rows"]
        self.assertEqual(first[0]["start"], 0.15)
        self.assertAlmostEqual(first[1]["end"], 1.4)
        self.assertEqual(second[0]["start"], 6)
        self.assertEqual(second[0]["offset"], 4)
        self.assertEqual(second[0]["length"], 5)
        self.assertEqual(self.job, original)

    def test_removed_and_added_words_do_not_shift_later_matches(self):
        self.job["paragraphs"][0]["text"] = "One. Two more words. Three!"
        row = playback_map(self.job)["rows"][0]
        self.assertEqual(row[1]["start"], 1)
        self.assertEqual(row[4]["start"], 6)
        self.assertLess(row[2]["start"], row[3]["start"])
        self.job["paragraphs"][0]["text"] = "Three!"
        self.assertEqual(playback_map(self.job)["rows"][0][0]["start"], 6)

    def test_cjk_contractions_and_subwords(self):
        job = make_job("mixed", text="你好，don't stop.")
        job["raw_segments"][0]["words"] = [
            dict(word="你好，", start=0, end=1),
            dict(word=" don", start=1.2, end=1.5),
            dict(word="'t", start=1.5, end=1.6),
            dict(word=" stop.", start=2, end=3),
        ]
        row = playback_map(job)["rows"][0]
        self.assertEqual([word["offset"] for word in row], [0, 1, 3, 9])
        self.assertEqual(row[2]["length"], 5)
        self.assertEqual(row[2]["start"], 1.2)
        self.assertEqual(row[2]["end"], 1.6)

    def test_punctuation_only_token_does_not_shift_next_onset(self):
        from app.word_timing import validated_words

        job = make_job("punctuation", text="Hello, WORLD!")
        segment = job["raw_segments"][0]
        segment["words"] = validated_words(segment["text"], [
            dict(word="hello", start=0, end=.2),
            dict(word=",", start=.2, end=.2),
            dict(word=" world", start=.5, end=.9),
        ])
        info = playback_map(job)
        self.assertFalse(info["estimated"])
        self.assertEqual(info["rows"][0][1], dict(offset=7, length=5, start=.5, end=.9))

    def test_merged_term_keeps_full_span_and_next_onset(self):
        self.job["paragraphs"][0]["text"] = "OneTwo! Three!"
        row = playback_map(self.job)["rows"][0]
        self.assertEqual((row[0]["start"], row[0]["end"]), (.15, 1.4))
        self.assertEqual(row[1]["start"], 6)

    def test_legacy_and_invalid_words_use_short_segment_bounds(self):
        self.job["raw_segments"] = [
            dict(text="One two.", start=0, end=2, words=[{"start": "bad"}]),
            dict(text="Three!", start=8, end=10),
        ]
        info = playback_map(self.job)
        self.assertTrue(info["estimated"])
        self.assertEqual(info["rows"][0][1]["end"], 2)
        self.assertEqual(info["rows"][0][2]["start"], 8)
        self.job.pop("raw_segments")
        self.job.pop("segments")
        self.assertEqual(len(playback_map(self.job)["rows"][0]), 3)

    def test_zero_duration_and_leading_insertion_remain_seekable(self):
        words = self.job["raw_segments"][0]["words"]
        words[0].update(start=0, end=0)
        words[1].update(start=0)
        self.job["paragraphs"][0]["text"] = "Added one two three."
        row = playback_map(self.job)["rows"][0]
        self.assertEqual(len(row), 4)
        self.assertTrue(all(w["start"] < w["end"] for w in row))
        self.assertTrue(all(a["end"] <= b["start"] for a, b in zip(row, row[1:])))
        self.assertEqual(row[-1]["start"], 6)

    def test_legacy_cache_is_optional_and_does_not_modify_job(self):
        with isolated_jobs_dir():
            words = self.job["raw_segments"][0].pop("words")
            save_job(self.job)
            folder = job_dir("playback")
            original = (folder / "job.json").read_bytes()
            with patch.object(align_playback, "align", return_value=[words]):
                align_playback.backfill("playback")
            result = main.get_job("playback")["playback"]
            self.assertFalse(result["estimated"])
            self.assertEqual(result["rows"][0][2]["start"], 6)
            self.assertEqual((folder / "job.json").read_bytes(), original)
            (folder / "playback.json").write_text("broken")
            self.assertTrue(main.get_job("playback")["playback"]["estimated"])
