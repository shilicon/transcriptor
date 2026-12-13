from __future__ import annotations

import copy
import json
import unittest
from unittest.mock import patch

from app import main, pipeline
from app.playback import playback_map
from app.utils import job_dir, load_job, save_job
from tests.support import isolated_jobs_dir, make_job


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
            (job_dir("alignment") / "audio.wav").write_bytes(b"fixture")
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
            (folder / "audio.wav").write_bytes(b"fixture")
            (folder / "playback.json").write_text(json.dumps([words]))
            result = main.get_job("playback")["playback"]
            self.assertFalse(result["estimated"])
            self.assertEqual(result["rows"][0][2]["start"], 6)
            self.assertEqual((folder / "job.json").read_bytes(), original)
            (folder / "playback.json").write_text("broken")
            self.assertTrue(main.get_job("playback")["playback"]["estimated"])

    def test_old_cache_survives_sentence_splitting_but_not_audio_replacement(self):
        from app.subtitle_alignment import resolve_timing
        with isolated_jobs_dir():
            words = self.job["raw_segments"][0].pop("words")
            self.job["segments"] = [
                dict(text="One two!", start=0, end=5, speaker_id="S1"),
                dict(text="THREE", start=5, end=10, speaker_id="S1"),
            ]
            save_job(self.job)
            folder = job_dir("playback")
            audio = folder / "audio.wav"
            audio.write_bytes(b"first")
            (folder / "playback.json").write_text(json.dumps([words]))
            snapshot, report = resolve_timing(self.job)
            self.assertTrue(report["complete"])
            self.assertEqual(snapshot["segments"][1]["start"], 6)
            self.assertEqual(main.get_job("playback")["playback"]["rows"][0][2]["start"], 6)
            audio.write_bytes(b"second")
            self.assertEqual(resolve_timing(self.job)[1]["aligned_segments"], 0)
            self.assertTrue(main.get_job("playback")["playback"]["needs_alignment"])

    def test_playback_and_export_share_cache_in_either_order(self):
        import time
        from app import subtitle_alignment as timing
        from app.playback import job_playback
        from tests.test_word_timing import fake_worker

        for export_first in (True, False):
            with (
                self.subTest(export_first=export_first),
                isolated_jobs_dir(),
                patch.object(timing, "model_path"),
                patch.object(timing, "_run_worker", side_effect=fake_worker) as worker,
            ):
                job = make_job("shared", text="Hello, world!")
                save_job(job)
                folder = job_dir("shared")
                (folder / "audio.wav").write_bytes(b"original")
                job_file = (folder / "job.json").read_bytes()
                self.assertTrue(main.get_job("shared")["playback"]["needs_alignment"])
                worker.assert_not_called()
                deadline = time.monotonic() + 5
                if export_first:
                    timing.prepare_subtitle_timing(job, deadline=deadline)
                else:
                    job_playback(job, deadline=deadline)

                job["segments"][0]["text"] = "HELLO world."
                snapshot, report = timing.prepare_subtitle_timing(job, deadline=deadline)
                info = job_playback(job)
                self.assertTrue(report["complete"])
                self.assertFalse(info["needs_alignment"])
                self.assertEqual(info["rows"][0][1]["start"], snapshot["segments"][0]["words"][1]["start"])
                self.assertEqual(worker.call_count, 1)
                self.assertFalse((folder / "playback.json").exists())
                self.assertEqual((folder / "job.json").read_bytes(), job_file)
                (folder / "audio.wav").write_bytes(b"replacement")
                self.assertTrue(job_playback(job)["estimated"])

    def test_read_only_playback_does_not_wait_for_model_lock(self):
        from app import subtitle_alignment as timing
        with isolated_jobs_dir(), patch.object(timing, "_MODEL_LOCK") as lock:
            save_job(self.job)
            (job_dir("playback") / "audio.wav").write_bytes(b"audio")
            info = main.get_job("playback")["playback"]
            self.assertTrue(info["estimated"])
            lock.acquire.assert_not_called()

    def test_background_alignment_is_authenticated_and_does_not_touch_job(self):
        from fastapi.testclient import TestClient
        from app import security, subtitle_alignment
        from tests.test_word_timing import fake_worker

        with (
            isolated_jobs_dir(),
            patch.object(subtitle_alignment, "model_path"),
            patch.object(subtitle_alignment, "_run_worker", side_effect=fake_worker) as worker,
            TestClient(main.app, base_url="http://127.0.0.1:8765") as client,
        ):
            job = make_job("background", text="Hello world!")
            save_job(job)
            folder = job_dir("background")
            (folder / "audio.wav").write_bytes(b"audio")
            url = "/api/jobs/background/playback/align"
            self.assertEqual(client.post(url).status_code, 401)
            worker.assert_not_called()
            headers = {security.SESSION_HEADER: security.TOKEN}
            result = client.post(url, headers=headers)
            self.assertEqual(result.status_code, 200)
            self.assertFalse(result.json()["playback"]["needs_alignment"])
            self.assertEqual(result.json()["playback"]["rows"][0][0]["start"], 0.4)
            self.assertEqual(worker.call_count, 1)
            self.assertEqual(job, load_job("background"))

    def test_background_result_rejected_after_edit(self):
        from fastapi import HTTPException
        from app import subtitle_alignment
        from tests.test_word_timing import fake_worker

        def edit(request, deadline, job_id):
            job = load_job(job_id)
            job["paragraphs"][0]["text"] = "New text."
            save_job(job)
            yield from fake_worker(request, deadline, job_id)

        with (
            isolated_jobs_dir(),
            patch.object(subtitle_alignment, "model_path"),
            patch.object(subtitle_alignment, "_run_worker", side_effect=edit),
        ):
            save_job(make_job("concurrent"))
            (job_dir("concurrent") / "audio.wav").write_bytes(b"audio")
            with self.assertRaises(HTTPException) as error:
                main.align_job_playback("concurrent")
            self.assertEqual(error.exception.status_code, 409)
            self.assertEqual(load_job("concurrent")["paragraphs"][0]["text"], "New text.")

    def test_automatic_exports_use_cached_times_without_loading_model(self):
        from app import exporters, subtitle_alignment
        with isolated_jobs_dir(), patch.object(subtitle_alignment, "_run_worker") as worker:
            words = self.job["raw_segments"][0].pop("words")
            save_job(self.job)
            folder = job_dir("playback")
            (folder / "audio.wav").write_bytes(b"fixture")
            (folder / "playback.json").write_text(json.dumps([words]))
            files = exporters.write_exports(self.job, folder)
            self.assertIn("00:00:00,150 --> 00:00:07,000", (folder / files["srt"]).read_text())
            self.assertIn("00:00:00.150 --> 00:00:07.000", (folder / files["vtt"]).read_text())
            worker.assert_not_called()

    def test_legacy_times_cannot_restore_silent_tail(self):
        from app.subtitle_alignment import resolve_timing
        from tests.test_audio_activity import write_audio

        with isolated_jobs_dir():
            words = self.job["raw_segments"][0].pop("words")
            save_job(self.job)
            folder = job_dir("playback")
            write_audio(folder / "audio.wav", [1000] * 4 + [0] * 6)
            (folder / "playback.json").write_text(json.dumps([words]))
            snapshot, report = resolve_timing(self.job)
            self.assertFalse(report["complete"])
            self.assertAlmostEqual(snapshot["segments"][0]["end"], 4.15, places=2)
            self.assertNotIn("words", snapshot["raw_segments"][0])

    def test_punctuation_only_edit_preserves_sentence_anchors(self):
        from app.subtitles import sync_subtitle_segments
        words = self.job["raw_segments"][0]["words"]
        self.job["segments"] = [
            dict(start=0, end=1.4, text="One two.", words=words[:2]),
            dict(start=6, end=7, text="Three!", words=words[2:]),
        ]
        self.job["paragraphs"][0].update(text="ONE TWO?! “Three!”", segment_indices=[0, 1])
        sync_subtitle_segments(self.job)
        first, last = self.job["segments"]
        self.assertEqual((first["text"], last["text"]), ("ONE TWO?!", "“Three!”"))
        self.assertEqual(first["words"] + last["words"], words)
