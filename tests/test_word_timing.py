from __future__ import annotations

import copy
import json
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi import HTTPException

from app import main, pipeline, subtitle_ai, subtitle_alignment as alignment
from app.formatting import split_segments_at_sentences
from app.subtitles import export_subtitle_lines, sync_subtitle_segments
from app.transcribe import transcribe
from app.utils import delete_job_storage, load_job, save_job
from app.word_timing import audio_identity, display_word_times, partition_words, validated_words
from tests.support import isolated_jobs_dir, make_job


def words_for(text, start=0, step=0.3):
    return [{"word": token, "start": start + i * step, "end": start + (i + 1) * step}
            for i, token in enumerate(text.split())]


def fake_worker(request, deadline, job_id):
    for index, batch in enumerate(request["batches"]):
        first, last = batch["core"]
        words = [words_for(item["text"], item["start"] + 0.4,
                           (item["end"] - item["start"] - 0.5) / len(item["text"].split()))
                 for item in batch["items"][first:last]]
        yield {"index": index, "words": words}


class WordTimingTests(unittest.TestCase):
    def test_sentence_split_keeps_pause_in_audio(self):
        text = "the tool chain. Yeah but can we fully utilize this data"
        words = words_for("the tool chain.", 150.76, 0.2) + words_for(
            "Yeah but can we fully utilize this data", 152.02, 0.3)
        source = {"start": 150.76, "end": 154.9, "text": text, "speaker_id": "S1", "words": words}
        result = split_segments_at_sentences([source])
        self.assertEqual(result[0]["end"], words[2]["end"])
        self.assertEqual(result[1]["start"], 152.02)
        self.assertEqual([w for s in result for w in s["words"]], words)
        self.assertEqual([s["speaker_id"] for s in result], ["S1", "S1"])

    def test_invalid_words_are_not_copied_into_split_sentences(self):
        result = split_segments_at_sentences([{
            "text": "First sentence. Second sentence.", "start": 0, "end": 4,
            "words": words_for("Unrelated text"),
        }])
        self.assertEqual(len(result), 2)
        self.assertTrue(all("words" not in segment for segment in result))

    def test_match_punctuation_case_and_contractions_without_changing_times(self):
        values = words_for("What I 'd say is that")
        parts = ["WHAT", "I'd", "say", "is", "that."]
        times = display_word_times(parts, values)
        self.assertEqual(times[1], (values[1]["start"], values[2]["end"]))
        self.assertIsNotNone(partition_words(["What I'd say", "is that"], values))

    def test_reject_stale_missing_nonfinite_or_backwards_words(self):
        valid = words_for("hello world")
        for value in [None, [], valid[:1], words_for("different words"),
                      [{**valid[0], "start": float("nan")}, valid[1]],
                      [valid[0], {**valid[1], "end": float("inf")}],
                      [valid[0], {**valid[1], "start": 0.1}],
                      [{**valid[0], "start": -1}, valid[1]],
                      [{"word": "hello", "start": 2, "end": 1}, valid[1]]]:
            with self.subTest(value=value):
                self.assertIsNone(validated_words("hello world", value))

    def test_edits_drop_stale_words_but_punctuation_and_speaker_edits_reuse_them(self):
        job = make_job("words-edit", text="Hello world.")
        job["segments"][0]["words"] = words_for("Hello world.")
        job["paragraphs"][0].update(text="HELLO, world!", speaker_id="S2")
        sync_subtitle_segments(job)
        self.assertIn("words", job["segments"][0])
        self.assertEqual(job["segments"][0]["speaker_id"], "S2")
        job["paragraphs"][0]["text"] = "Hello everyone!"
        sync_subtitle_segments(job)
        self.assertNotIn("words", job["segments"][0])

    def test_new_transcription_requests_and_preserves_word_times(self):
        words = words_for("Hello world", start=1)
        whisper = Mock()
        whisper.transcribe.return_value = {"segments": [{
            "text": "Hello world", "start": 0, "end": 2, "words": words}]}
        with patch.dict(sys.modules, {"mlx_whisper": whisper}), patch(
            "app.transcribe.model_path", return_value=Path("/local/model")
        ), patch("app.transcribe.audio_activity_end", return_value=None):
            result = transcribe(Path("/local/audio.wav"), "large-v3")
        self.assertTrue(whisper.transcribe.call_args.kwargs["word_timestamps"])
        self.assertEqual(result[0]["words"], words)

    def test_pipeline_saves_words_in_raw_and_sentence_segments(self):
        with isolated_jobs_dir() as (_, jobs):
            job = make_job("words-pipeline", status="queued", text="Hello. World.")
            save_job(job)
            audio = jobs / job["id"] / "audio.wav"
            audio.write_bytes(b"synthetic audio")
            words = words_for("Hello. World.", start=1)
            with patch.object(pipeline, "probe_duration", return_value=10), patch.object(
                pipeline, "extract_audio"
            ), patch.object(pipeline, "transcribe", return_value=[{
                "text": "Hello. World.", "start": 0, "end": 10, "words": words,
            }]), patch.object(pipeline, "diarize_turns",
                side_effect=lambda segments, *a, **kw: (segments, [0] * len(segments), 1)):
                pipeline.run_pipeline(job["id"])
            saved = load_job(job["id"])
            self.assertEqual(saved["status"], "done")
            self.assertEqual(saved["word_timing_audio"], audio_identity(audio))
            self.assertEqual(saved["raw_segments"][0]["words"], words)
            self.assertEqual([w for s in saved["segments"] for w in s["words"]], words)

    def test_basic_export_uses_word_boundaries_and_handles_indivisible_tokens(self):
        text = "Alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu"
        words = words_for(text, start=1)
        job = {"segments": [{"text": text, "start": 0, "end": 10, "words": words}]}
        lines = export_subtitle_lines(job)
        self.assertGreater(len(lines), 1)
        self.assertEqual(lines[0][0], 1)
        self.assertTrue(all(line[0] in [w["start"] for w in words] for line in lines))
        token = "a" * 100
        job["segments"] = [{"text": token, "start": 0, "end": 10, "words": words_for(token, 2, 1)}]
        self.assertEqual(export_subtitle_lines(job), [(2, 3, token, "")])


class CachedAlignmentTests(unittest.TestCase):
    def setUp(self):
        # These tests exercise alignment orchestration with synthetic worker
        # responses; they must not require downloaded models or GPU hardware.
        self.enterContext(patch.object(alignment, "model_path", return_value=Path("/local/model")))

    def fixture(self, jobs, count=3):
        job = make_job("aligned-old")
        job["audio"]["duration"] = count * 40
        job["segments"] = [{"text": f"This is section {i}.", "start": i * 40, "end": i * 40 + 4,
                            "speaker_id": "S1"} for i in range(count)]
        save_job(job)
        (jobs / job["id"] / "audio.wav").write_bytes(b"synthetic audio")
        return job

    def prepare(self, job):
        return alignment.prepare_subtitle_timing(job, deadline=time.monotonic() + 10)

    def test_cache_reuses_unedited_batches_without_touching_transcript(self):
        with isolated_jobs_dir() as (_, jobs), patch.object(alignment, "_run_worker", side_effect=fake_worker) as worker:
            job = self.fixture(jobs)
            before = copy.deepcopy(job)
            aligned, report = self.prepare(job)
            self.assertTrue(report["complete"])
            self.assertEqual(job, before)
            self.assertEqual(load_job(job["id"]), before)
            self.assertGreater(aligned["segments"][0]["start"], job["segments"][0]["start"])
            worker.reset_mock()
            # Speaker and export options do not affect the audio/text cache.
            job["segments"][0]["speaker_id"] = "S2"
            job["translations"] = {"Chinese": {"texts": {}}}
            with patch.object(alignment, "model_path", side_effect=RuntimeError("Model removed")):
                second, report = self.prepare(job)
            self.assertTrue(report["complete"])
            worker.assert_not_called()
            self.assertEqual(second["segments"][0]["speaker_id"], "S2")
            job["segments"][1]["text"] = "This is edited section one."
            self.assertTrue(self.prepare(job)[1]["complete"])
            self.assertEqual(len(worker.call_args.args[0]["batches"]), 1)
            self.assertEqual(worker.call_args.args[0]["batches"][0]["indices"], [1])

    def test_replaced_audio_invalidates_saved_and_cached_words(self):
        with isolated_jobs_dir() as (_, jobs), patch.object(alignment, "_run_worker", side_effect=fake_worker) as worker:
            job = self.fixture(jobs)
            audio = jobs / job["id"] / "audio.wav"
            aligned, _ = self.prepare(job)
            aligned["word_timing_audio"] = audio_identity(audio)
            worker.reset_mock()
            self.assertTrue(self.prepare(aligned)[1]["complete"])
            worker.assert_not_called()
            audio.write_bytes(b"replacement audio is different")
            self.assertTrue(self.prepare(aligned)[1]["complete"])
            self.assertEqual(len(worker.call_args.args[0]["batches"]), 3)

    def test_partial_timeout_caches_completed_batches_for_retry(self):
        def partial(request, deadline, job_id):
            yield next(fake_worker(request, deadline, job_id))
            raise alignment.AlignmentError("测试超时")

        with isolated_jobs_dir() as (_, jobs):
            job = self.fixture(jobs)
            with patch.object(alignment, "_run_worker", side_effect=partial):
                _, report = self.prepare(job)
            self.assertFalse(report["complete"])
            self.assertEqual(report["aligned_segments"], 1)
            self.assertIn("估算时间", report["message"])
            with patch.object(alignment, "_run_worker", side_effect=fake_worker) as worker:
                self.assertTrue(self.prepare(job)[1]["complete"])
                self.assertEqual(len(worker.call_args.args[0]["batches"]), 2)

    def test_bad_cache_and_missing_worker_results_cannot_be_accepted(self):
        with isolated_jobs_dir() as (_, jobs):
            job = self.fixture(jobs, count=1)
            with patch.object(alignment, "_run_worker", side_effect=fake_worker):
                self.prepare(job)
            path = jobs / job["id"] / alignment._CACHE_NAME
            cache = json.loads(path.read_text())
            for value in cache["batches"].values():
                value[0][0]["start"] = float("nan")
            path.write_text(json.dumps(cache))
            with patch.object(alignment, "_run_worker", return_value=iter([])):
                _, report = self.prepare(job)
            self.assertFalse(report["complete"])
            self.assertEqual(report["aligned_segments"], 0)

    def test_deleted_job_is_not_recreated_by_alignment_cache(self):
        def deleted(request, deadline, job_id):
            result = next(fake_worker(request, deadline, job_id))
            delete_job_storage(job_id)
            yield result

        with isolated_jobs_dir() as (_, jobs):
            job = self.fixture(jobs, count=1)
            with patch.object(alignment, "_run_worker", side_effect=deleted):
                self.assertFalse(self.prepare(job)[1]["complete"])
            self.assertFalse((jobs / job["id"]).exists())
            # This fixture ID is reused by independent tests.
            from app.utils import clear_job_deleted
            clear_job_deleted(job["id"])

    def test_worker_timeout_terminates_the_process(self):
        spawned = []
        real_popen = subprocess.Popen

        def popen(*args, **kwargs):
            child = real_popen([sys.executable, "-c", "import time; time.sleep(10)"], **kwargs)
            spawned.append(child)
            return child

        with patch.object(alignment.subprocess, "Popen", side_effect=popen):
            with self.assertRaises(alignment.AlignmentError):
                list(alignment._run_worker({}, time.monotonic() + 0.1, "timeout-probe"))
        self.assertIsNotNone(spawned[0].poll())

    def test_adjacent_window_jitter_trims_tail_without_moving_next_onset(self):
        def overlap(request, deadline, job_id):
            for result in fake_worker(request, deadline, job_id):
                if result["index"] == 0:
                    result["words"][0][-1]["end"] = 40.5
                yield result

        with isolated_jobs_dir() as (_, jobs):
            job = self.fixture(jobs, count=2)
            job["segments"][0]["end"] = 40
            # Force separate windows but within the validation padding.
            with patch.object(alignment, "_run_worker", side_effect=overlap):
                aligned, report = self.prepare(job)
            self.assertTrue(report["complete"])
            self.assertEqual(aligned["segments"][1]["start"], 40.4)
            self.assertEqual(aligned["segments"][0]["end"], 40.4)

    def test_filler_cleanup_and_bilingual_export_keep_acoustic_anchors(self):
        def ai_request(system, body, *args, **kwargs):
            if body["task"] == "remove_fillers":
                return {"decisions": [{"id": item["id"], "remove": True} for item in body["candidates"]]}
            return {"cues": [body["text"]]}

        def translate(lines, *args, **kwargs):
            return [(start, end, "这是字幕译文", speaker) for start, end, _, speaker in lines]

        with isolated_jobs_dir() as (_, jobs):
            job = self.fixture(jobs, count=1)
            segment = job["segments"][0]
            segment["text"] = "You know, I think this works."
            segment["words"] = words_for("You know,", 0, 0.2) + words_for("I think this works.", 1.7, 0.3)
            job["word_timing_audio"] = audio_identity(jobs / job["id"] / "audio.wav")
            before = copy.deepcopy(job)
            report = {}
            with patch.object(subtitle_ai, "_request_json", side_effect=ai_request), patch.object(
                main, "translate_subtitle_lines", side_effect=translate
            ), patch.object(alignment, "_run_worker") as worker:
                lines = main._prepare_subtitle_lines(job, smart=True, remove_fillers=True,
                    max_words=10, max_chars=70, api_key="synthetic", target_languages=["Chinese"],
                    report=report, export_id=None)
            worker.assert_not_called()
            self.assertEqual(lines, [(1.7, 2.9, "I think this works.\n这是字幕译文", "S1")])
            self.assertEqual(report["timing"], "acoustic")
            self.assertEqual(report["mode"], "ai")
            self.assertEqual(job, before)

    def test_missing_audio_is_reported_even_if_ai_succeeds(self):
        with isolated_jobs_dir():
            job = make_job("no-audio")
            report = {}
            def smart(job, **kwargs):
                kwargs["report"].update(mode="ai", message="AI 语义分行与复审已完成。", timing="estimated")
                return [(0, 10, "Original approved text.", "S1")]
            with patch.object(main, "smart_subtitle_lines", side_effect=smart):
                main._prepare_subtitle_lines(job, smart=True, remove_fillers=False,
                    max_words=10, max_chars=70, api_key="synthetic", target_languages=[],
                    report=report, export_id=None)
            self.assertEqual(report["mode"], "partial")
            self.assertIn("找不到本地音频", report["message"])
            self.assertIn("确认继续导出", report["message"])

    def test_concurrent_transcript_edit_still_rejects_export(self):
        with isolated_jobs_dir() as (_, jobs):
            job = self.fixture(jobs, count=1)
            def edit(request, deadline, job_id):
                latest = load_job(job_id)
                latest["paragraphs"][0]["text"] = "A concurrent edit"
                save_job(latest)
                yield from fake_worker(request, deadline, job_id)
            with patch.object(alignment, "_run_worker", side_effect=edit):
                with self.assertRaises(HTTPException) as error:
                    main._prepare_export(job["id"], "srt", include_translation=False, subtitle_report={})
            self.assertEqual(error.exception.status_code, 409)


if __name__ == "__main__":
    unittest.main()
