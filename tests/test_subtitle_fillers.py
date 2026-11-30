from __future__ import annotations

import copy
import json
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import main, security, subtitle_ai as ai
from app.subtitles import render_srt, split_bilingual_lines
from app.utils import load_job, save_job
from tests.support import isolated_jobs_dir, make_job


def job_for(text):
    return {"segments": [{"start": 0, "end": 10, "text": text, "speaker_id": "S1"}]}


class FillerCleanupTests(unittest.TestCase):
    def run_cleanup(self, job, decide=None, **kwargs):
        calls = []

        def request(system, body, *args, **kw):
            calls.append(copy.deepcopy(body))
            if body["task"] == "remove_fillers":
                if decide:
                    return decide(body)
                return {"decisions": [{"id": c["id"], "remove": True}
                                      for c in body["candidates"]]}
            return {"cues": [section["text"] for section in body["sections"]]}

        report = {}
        with patch.object(ai, "_request_json", side_effect=request):
            lines = ai.smart_subtitle_lines(job, report=report,
                                            **({"api_key": "synthetic", "remove_fillers": True} | kwargs))
        return lines, report, calls

    def test_only_selected_occurrence_is_removed_before_segmentation(self):
        job = job_for("We, you know, ship chips. The people you know can help. Um, yes.")
        before = copy.deepcopy(job)
        lines, report, calls = self.run_cleanup(job, lambda body: {
            "decisions": [{"id": c["id"], "remove": c["id"] in {0, 2}}
                          for c in body["candidates"]],
        })
        self.assertEqual(" ".join(line[2] for line in lines),
                         "We ship chips. The people you know can help. yes.")
        self.assertEqual(calls[1]["text"], lines[0][2])
        self.assertEqual(report["filler_cleanup"]["removed_count"], 2)
        self.assertEqual(report["filler_cleanup"]["removed_words"], 3)
        self.assertEqual(report["mode"], "ai")
        self.assertEqual(job, before)

    def test_disabled_cleanup_preserves_fillers_and_makes_no_cleanup_calls(self):
        text = "We, you know, ship chips."
        lines, report, calls = self.run_cleanup(job_for(text), remove_fillers=False)
        self.assertEqual(lines[0][2], text)
        self.assertNotIn("filler_cleanup", report)
        self.assertEqual([call["task"] for call in calls], ["plan", "review"])

    def test_ai_can_keep_all_meaningful_candidates(self):
        text = "The people you know can help."
        lines, report, _ = self.run_cleanup(job_for(text), lambda body: {
            "decisions": [{"id": c["id"], "remove": False} for c in body["candidates"]],
        })
        self.assertEqual(lines[0][2], text)
        self.assertEqual(report["filler_cleanup"]["removed_count"], 0)

    def test_ambiguous_markers_and_knowledge_clauses_are_protected(self):
        for text in ["Companies like Cadence ship tools.", "It took like 14 hours.",
                     "I mean the blue one, not the red one.", "Do you know the answer?",
                     "You know what happens to the underbody.", "You know how it works.",
                     "She visited the ER."]:
            with self.subTest(text=text):
                lines, report, calls = self.run_cleanup(job_for(text))
                self.assertEqual(lines[0][2], text)
                self.assertNotIn("remove_fillers", [call["task"] for call in calls])
                self.assertEqual(report["filler_cleanup"]["removed_count"], 0)

    def test_invalid_or_incomplete_decisions_keep_entire_batch_and_warn(self):
        text = "We, you know, ship chips, um, daily."
        for response in [{}, {"decisions": []}, {"decisions": [True]},
                         {"decisions": [{"id": 0, "remove": True}]},
                         {"decisions": [{"id": 999, "remove": True}]},
                         {"decisions": [{"id": True, "remove": True}]},
                         {"decisions": [{"id": 0, "remove": "true"}]},
                         {"decisions": [{"id": 0, "remove": True}] * 2}]:
            with self.subTest(response=response):
                lines, report, calls = self.run_cleanup(job_for(text), lambda body: response)
                self.assertEqual(lines[0][2], text)
                self.assertEqual(report["mode"], "partial")
                self.assertEqual(report["filler_cleanup"]["removed_count"], 0)
                self.assertIn("去水词未完成", report["message"])
                self.assertIn("previous_error", calls[1])

    def test_missing_key_and_timeout_preserve_text_and_report_failure(self):
        text = "Um, we ship chips."
        for kwargs, budget in [({"api_key": ""}, 240), ({}, 0)]:
            with patch.object(ai, "EXPORT_AI_SECONDS", budget):
                lines, report, calls = self.run_cleanup(job_for(text), **kwargs)
            self.assertEqual(lines[0][2], text)
            self.assertEqual(calls, [])
            self.assertEqual(report["mode"], "fallback")
            self.assertEqual(report["filler_cleanup"]["status"], "partial")

    def test_punctuation_and_original_word_times_survive_deletion(self):
        for text, expected in [("We ship, you know.", "We ship."),
                               ("We ship, um. They test.", "We ship. They test."),
                               ("We ship; um, they test.", "We ship; they test."),
                               ("We use: um, chips.", "We use: chips."),
                               ("Um, we, you know, ship.", "we ship.")]:
            with self.subTest(text=text):
                source_words = ai._words(ai.export_subtitle_lines(job_for(text), split=False), 70)
                lines, _, _ = self.run_cleanup(job_for(text))
                self.assertEqual(" ".join(line[2] for line in lines), expected)
                first_kept = next(w for w in source_words if w.text.lower().startswith("we"))
                self.assertEqual(lines[0][0], first_kept.start)
                self.assertLessEqual(lines[-1][1], 10)
                self.assertGreater(lines[0][1], lines[0][0])

    def test_punctuation_transfer_respects_character_limit(self):
        word = "a" * 50
        lines, _, _ = self.run_cleanup(job_for(word + " um."), max_chars=50)
        self.assertEqual(lines[0][2], word)

    def test_filler_only_short_input_becomes_empty_subtitles(self):
        lines, report, calls = self.run_cleanup(job_for("Um, uh."))
        self.assertEqual(lines, [])
        self.assertEqual(report["filler_cleanup"]["removed_count"], 2)
        self.assertEqual(render_srt({}, lines=lines), "")
        self.assertEqual(len(calls), 1)
        self.assertIn("没有可导出", report["message"])

    def test_candidate_never_crosses_speaker_sentence_or_long_pause(self):
        for speaker, start, left in [("S2", 1, "you"), ("S1", 4, "you"), ("S1", 1, "you.")]:
            words = ai._words([(0, 1, left, "S1"), (start, start + 1, "know this", speaker)], 70)
            self.assertEqual(ai._filler_candidates(words), [])

    def test_phrase_across_batch_boundary_is_judged_once(self):
        # Force the request boundary between 'you' and 'know'.
        real_batches = ai._batches
        def batches(words):
            return [(0, 2), (2, len(words))] if len(words) == 4 else real_batches(words)
        with patch.object(ai, "_batches", side_effect=batches):
            lines, report, calls = self.run_cleanup(job_for("We you know ship."))
        self.assertEqual(" ".join(line[2] for line in lines), "We ship.")
        self.assertEqual(report["filler_cleanup"]["removed_count"], 1)
        cleaning = [call for call in calls if call["task"] == "remove_fillers"]
        self.assertEqual(len(cleaning), 1)
        self.assertIn("you know", cleaning[0]["text"])

    def test_deleted_intervening_speaker_does_not_merge_turns(self):
        job = {"segments": [
            {"start": i, "end": i + 1, "text": text, "speaker_id": speaker}
            for i, (text, speaker) in enumerate([("We ship", "S1"), ("Um", "S2"), ("chips.", "S1")])
        ]}
        lines, _, _ = self.run_cleanup(job)
        self.assertEqual([line[2] for line in lines], ["We ship", "chips."])
        self.assertEqual([line[:2] for line in lines], [(0, 1), (2, 3)])

    def test_removed_fillers_never_leave_orphan_translations(self):
        source = [(0, 1, "We ship.\n我们生产。", "S1"),
                  (1, 2, "Um.\n已有译文。", "S1"),
                  (2, 3, "They test.\n他们测试。", "S1")]
        with patch.object(ai, "export_subtitle_lines", return_value=source):
            lines, report, _ = self.run_cleanup({})
        original, translated = split_bilingual_lines(lines)
        self.assertEqual(" ".join(line[2] for line in original), "We ship. They test.")
        self.assertEqual(translated, [])
        self.assertFalse(any(line[:2] == (1, 2) for line in lines))

    def test_failed_batch_does_not_undo_other_batches(self):
        job = {"segments": [
            {"start": i * 60, "end": i * 60 + 1, "text": text, "speaker_id": "S1"}
            for i, text in enumerate(["Um, good batch.", "Uh, failed batch."])
        ]}
        def decide(body):
            if "failed" in body["text"]:
                raise ai.SubtitleAIError("测试错误")
            return {"decisions": [{"id": c["id"], "remove": True} for c in body["candidates"]]}
        lines, report, _ = self.run_cleanup(job, decide)
        self.assertEqual([line[2] for line in lines], ["good batch.", "Uh, failed batch."])
        self.assertEqual(report["mode"], "partial")
        self.assertEqual(report["filler_cleanup"]["removed_count"], 1)

    def test_unsupported_language_warns_instead_of_silently_skipping(self):
        lines, report, calls = self.run_cleanup(job_for("这是中文逐字稿。"))
        self.assertEqual(calls, [])
        self.assertEqual(report["mode"], "partial")
        self.assertEqual(report["filler_cleanup"]["status"], "unsupported")


class FillerExportTests(unittest.TestCase):
    def test_single_and_dual_options_activate_cleanup_and_preserve_saved_job(self):
        with isolated_jobs_dir():
            job = make_job("fillers", "done", text="Um, we ship chips.")
            job["translations"] = {"Chinese": {"texts": {"p0001": "我们生产芯片。"}}}
            save_job(job)
            original = load_job(job["id"])
            def request(system, body, *args, **kw):
                if body["task"] == "remove_fillers":
                    return {"decisions": [{"id": c["id"], "remove": True} for c in body["candidates"]]}
                if body["task"] in {"translate_subtitles", "review_subtitle_translation"}:
                    self.assertTrue(all("Um" not in c["original"] for c in body["cues"]))
                    return {"translations": [{"id": c["id"], "text": "我们生产芯片", "aligned": True}
                                             for c in body["cues"]]}
                return {"cues": [s["text"] for s in body["sections"]]}
            with patch.object(ai, "_request_json", side_effect=request), TestClient(
                main.app, base_url="http://127.0.0.1:8765",
            ) as client:
                for ext in ("srt", "vtt"):
                    for dual in (False, True):
                        path = "subtitles/dual" if dual else f"export.{ext}"
                        response = client.get(f"/api/jobs/{job['id']}/{path}", params={
                            "remove_fillers": "true", "smart_subtitles": "false",
                            "subtitle_format": ext, "translation_language": "Chinese",
                        }, headers={security.SESSION_HEADER: security.TOKEN,
                                    "X-Transcriptor-DeepSeek-Key": "synthetic"})
                        self.assertEqual(response.status_code, 200, response.text)
                        if dual:
                            result = response.json()
                            report = result["subtitle_report"]
                            text = result["original"]
                            self.assertIn("我们生产芯片", result["translation"])
                        else:
                            report = json.loads(response.headers["X-Transcriptor-Subtitle-Report"])
                            text = response.text
                        self.assertEqual(report["filler_cleanup"]["removed_count"], 1)
                        self.assertNotIn("Um", text)
                        self.assertIn("we ship chips", text)
                        self.assertEqual(load_job(job["id"]), original)


if __name__ == "__main__":
    unittest.main()
