from __future__ import annotations

import copy
import re
import unittest
from collections import Counter
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import main, security, subtitle_ai, subtitle_translation as translation
from app.subtitles import render_srt, render_vtt
from app.utils import load_job, save_job
from tests.support import isolated_jobs_dir, make_job


class SubtitleTranslationTests(unittest.TestCase):
    def test_review_corrects_meaning_at_final_cue_ids_and_preserves_times(self):
        lines = [(4.8, 7.152, "But I thought it was very interesting", "S1"),
                 (7.152, 9, "in 2026", "S1"),
                 (158.802, 161.78, "but they are built beyond chips", "S2")]
        expected = ["但我觉得这非常有意思", "在2026年", "但其构建范围超越了芯片"]
        calls, stages, report = [], [], {}

        def request(system, body, *args, **kwargs):
            calls.append(copy.deepcopy(body))
            self.assertEqual([c["original"] for c in body["cues"]], [line[2] for line in lines])
            self.assertEqual([c["speaker"] for c in body["cues"]], ["S1", "S1", "S2"])
            if body["task"] == "translate_subtitles":
                return {"translations": [{"id": 1, "text": "2026，但我觉得很有意思"},
                                         {"id": 2, "text": "在2026年"},
                                         {"id": 3, "text": "但它们是芯片"}]}
            self.assertIn("2026", body["cues"][0]["translation"])
            return {"translations": [{"id": i + 1, "text": expected[i], "aligned": True}
                                     for i in reversed(range(3))]}

        with patch.object(subtitle_ai, "_request_json", side_effect=request):
            result = translation.translate_subtitle_lines(lines, "简体中文", api_key="synthetic",
                                                          on_progress=stages.append, report=report)
        self.assertEqual([line[2] for line in result], expected)
        self.assertEqual([(s, e, who) for s, e, _, who in lines],
                         [(s, e, who) for s, e, _, who in result])
        self.assertEqual(stages, ["translating_subtitles", "reviewing_subtitle_translation"])
        self.assertEqual(report["subtitle_translations"][0]["cue_count"], 3)
        for renderer in (render_srt, render_vtt):
            original, translated = renderer({}, lines=lines), renderer({}, lines=result)
            self.assertEqual([x for x in original.splitlines() if "-->" in x],
                             [x for x in translated.splitlines() if "-->" in x])
            self.assertEqual(translated.count("-->"), 3)

    def test_invalid_or_unaligned_responses_never_produce_partial_translation(self):
        lines = [(0, 1, "In 2026", "S1"), (1, 2, "we grew", "S1")]
        good = [{"id": 1, "text": "在2026年", "aligned": True},
                {"id": 2, "text": "我们增长了", "aligned": True}]
        invalid = [None, {}, {"translations": []}, {"translations": good[:1]},
                   {"translations": good + good[:1]}]
        for field, value in [("id", True), ("id", "1"), ("id", 99), ("text", ""),
                             ("text", None), ("text", "。"), ("text", "_"),
                             ("text", "2026" + "字" * 80), ("aligned", False), ("aligned", "true")]:
            altered = copy.deepcopy(good)
            altered[0][field] = value
            invalid.append({"translations": altered})
        for bad in invalid:
            with self.subTest(bad=bad):
                def request(system, body, *args, **kwargs):
                    return {"translations": good} if body["task"] == "translate_subtitles" else bad
                with patch.object(subtitle_ai, "_request_json", side_effect=request):
                    with self.assertRaises(translation.SubtitleTranslationError):
                        translation.translate_subtitle_lines(lines, "Chinese", api_key="synthetic")

    def test_chinese_numeral_equivalent_is_accepted(self):
        lines = [(0, 1, "In 2026", "S1")]
        calls = []

        def request(system, body, *args, **kwargs):
            calls.append(body["task"])
            return {
                "translations": [
                    {"id": 1, "text": "在二〇二六年", "aligned": True}
                ]
            }

        with patch.object(subtitle_ai, "_request_json", side_effect=request):
            result = translation.translate_subtitle_lines(
                lines,
                "简体中文",
                api_key="synthetic",
            )
        self.assertEqual(result[0][2], "在二〇二六年")
        self.assertEqual(calls, ["translate_subtitles", "review_subtitle_translation"])

    def test_review_number_mismatch_keeps_validated_draft(self):
        lines = [(0, 1, "There are 100 chips", "S1")]
        calls, report = [], {}

        def request(system, body, *args, **kwargs):
            calls.append(body["task"])
            if body["task"] == "translate_subtitles":
                return {
                    "translations": [
                        {"id": 1, "text": "这里有一百个芯片"}
                    ]
                }
            return {
                "translations": [
                    {"id": 1, "text": "这里有很多个芯片", "aligned": True}
                ]
            }

        with patch.object(subtitle_ai, "_request_json", side_effect=request):
            result = translation.translate_subtitle_lines(
                lines,
                "简体中文",
                api_key="synthetic",
                report=report,
            )
        self.assertEqual(result[0][2], "这里有一百个芯片")
        self.assertEqual(calls, ["translate_subtitles",
                                 "review_subtitle_translation",
                                 "review_subtitle_translation"])
        self.assertEqual(
            report["subtitle_translations"][0]["status"],
            "partial",
        )
        self.assertEqual(
            report["subtitle_translations"][0]["review_fallbacks"],
            1,
        )

    def test_failed_translation_retries_only_its_batch_with_feedback(self):
        calls = []
        def request(system, body, *args, **kwargs):
            calls.append(copy.deepcopy(body))
            if len(calls) == 1:
                return {"translations": []}
            return {"translations": [{"id": 1, "text": "你好", "aligned": True}]}
        with patch.object(subtitle_ai, "_request_json", side_effect=request):
            translation.translate_subtitle_lines([(0, 1, "Hello", "S1")], "Chinese", api_key="synthetic")
        self.assertEqual(len(calls), 3)
        self.assertIn("previous_error", calls[1])

    def test_repairs_only_failed_cue_with_actual_bad_text_and_filters_reference(self):
        lines = [(1060, 1062, "Hello", "S1"),
                 (1069.732, 1075.621, "14 hours on eight a 100 GPUs", "S1"),
                 (1076, 1078, "to generate data", "S1")]
        reference = {"paragraphs": [{"id": "p1", "start": 1069, "end": 1076,
                                     "text": lines[1][2]}],
                     "translations": {"Chinese": {"texts": {"p1": "14小时在800块GPU上"}}}}
        calls = []

        def request(system, body, *args, **kwargs):
            calls.append(copy.deepcopy(body))
            self.assertEqual(body["reference_translation"], [])
            self.assertIn("A100", system)
            if len(calls) == 1:
                return {"translations": [{"id": 1, "text": "你好"},
                                         {"id": 2, "text": "14小时在800块GPU上"},
                                         {"id": 3, "text": "来生成数据"}]}
            if len(calls) == 2:
                self.assertEqual([c["id"] for c in body["cues"]], [2])
                self.assertEqual(body["repairs"][0]["failed_translation"], "14小时在800块GPU上")
                self.assertIn("A100", body["repairs"][0]["problem"])
                self.assertEqual(body["repair_context"][0]["before"][0]["original"], "Hello")
                return {"translations": [{"id": 2, "text": "在8块A100 GPU上花了14小时"}]}
            return {"translations": [{"id": c["id"], "text": c["translation"], "aligned": True} for c in body["cues"]]}

        with patch.object(subtitle_ai, "_request_json", side_effect=request):
            result = translation.translate_subtitle_lines(lines, "Chinese", api_key="synthetic", reference_job=reference)
        self.assertEqual(len(calls), 3)
        self.assertEqual(result[1], (1069.732, 1075.621, "在8块A100 GPU上花了14小时", "S1"))
        self.assertEqual(result[0][2], "你好")

    def test_review_preserves_successful_cues_and_marks_partial_for_confirmation(self):
        lines = [(0, 1, "Hello", "S1"), (1, 2, "8 A100 GPUs", "S1")]
        report, review_ids = {"mode": "ai"}, []

        def request(system, body, *args, **kwargs):
            review = body["task"] == "review_subtitle_translation"
            if review:
                review_ids.append([c["id"] for c in body["cues"]])
            return {"translations": [{"id": c["id"], "aligned": True,
                                      "text": (("您好" if review else "你好") if c["id"] == 1
                                               else ("800块GPU" if review else "8块A100 GPU"))}
                                     for c in body["cues"]]}

        with patch.object(subtitle_ai, "_request_json", side_effect=request):
            result = translation.translate_subtitle_lines(lines, "Chinese", api_key="synthetic", report=report)
        self.assertEqual([line[2] for line in result], ["您好", "8块A100 GPU"])
        self.assertEqual(review_ids, [[1, 2], [2]])
        self.assertEqual(report["mode"], "partial")
        self.assertEqual(report["subtitle_translations"][0]["fallback_cue_ids"], [2])

    def test_persistent_failure_identifies_cue_time_and_source(self):
        with patch.object(subtitle_ai, "_request_json", return_value={"translations": [{"id": 1, "text": "800块GPU"}]}):
            with self.assertRaisesRegex(translation.SubtitleTranslationError, r"17:49.*eight A100 GPUs.*A100"):
                translation.translate_subtitle_lines([(1069.732, 1075, "eight A100 GPUs", "S1")], "Chinese", api_key="synthetic")

    def test_context_crosses_batches_but_only_requested_ids_are_returned(self):
        lines = [(i, i + 1, f"Sentence {i}", "S1") for i in range(6)]
        calls = []
        def request(system, body, *args, **kwargs):
            calls.append(copy.deepcopy(body))
            if body["task"] == "review_subtitle_translation":
                self.assertEqual(sum(c["task"] == "translate_subtitles" for c in calls), 3)
            return {"translations": [{"id": c["id"], "text": c["original"], "aligned": True}
                                     for c in reversed(body["cues"])]}
        with patch.object(translation, "MAX_BATCH_CUES", 2), patch.object(subtitle_ai, "_request_json", side_effect=request):
            result = translation.translate_subtitle_lines(lines, "Chinese", api_key="synthetic")
        self.assertEqual(result, lines)
        middle = next(c for c in calls if c["task"] == "translate_subtitles" and c["cues"][0]["id"] == 3)
        self.assertEqual([c["id"] for c in middle["context"]["before"]], [1, 2])
        self.assertEqual([c["id"] for c in middle["context"]["after"]], [5, 6])

    def test_malformed_577_to_600_recovers_in_translation_and_review(self):
        lines = [(i, i + 1, f"Sentence {i + 1}", "S1" if i < 576 else "S2")
                 for i in range(624)]
        for failure_stage in ("translate_subtitles", "review_subtitle_translation"):
            with self.subTest(stage=failure_stage):
                calls = []

                def request(system, body, *args, **kwargs):
                    calls.append(copy.deepcopy(body))
                    cues = body["cues"]
                    if body["task"] == failure_stage and 577 <= cues[0]["id"] <= 600 and len(cues) > 6:
                        # Exercise the same JSON parsing failure as the real export.
                        return subtitle_ai._extract_json('{"translations":[')
                    reviewing = body["task"] == "review_subtitle_translation"
                    if reviewing:
                        self.assertEqual([c["translation"] for c in cues],
                                         [f"译文{c['id']}" for c in cues])
                    prefix = "复审" if reviewing else "译文"
                    return {"translations": [{"id": c["id"], "text": f"{prefix}{c['id']}", "aligned": True}
                                             for c in reversed(cues)]}

                with patch.object(subtitle_ai, "_request_json", side_effect=request):
                    result = translation.translate_subtitle_lines(lines, "Chinese", api_key="synthetic")
                self.assertEqual(result, [(s, e, f"复审{i + 1}", who)
                                          for i, (s, e, _, who) in enumerate(lines)])
                counts = Counter((b["task"], b["cues"][0]["id"], b["cues"][-1]["id"]) for b in calls)
                for stage in ("translate_subtitles", "review_subtitle_translation"):
                    for start in range(1, 625, 24):
                        self.assertEqual(counts[stage, start, start + 23],
                                         2 if stage == failure_stage and start == 577 else 1)
                self.assertEqual(counts[failure_stage, 577, 588], 2)
                self.assertEqual(counts[failure_stage, 589, 600], 2)
                for start in range(577, 601, 6):
                    self.assertEqual(counts[failure_stage, start, start + 5], 1)
                child = next(b for b in calls if b["task"] == failure_stage
                             and b["cues"][0]["id"] == 577 and len(b["cues"]) == 6)
                self.assertIn("有效 JSON", child["previous_error"])
                self.assertEqual([c["id"] for c in child["context"]["before"]], [574, 575, 576])
                self.assertEqual([c["id"] for c in child["context"]["after"]], [583, 584, 585])

    def test_incomplete_translation_and_unaligned_review_can_recover_in_smaller_batches(self):
        lines = [(i, i + 1, "Hello", "S1") for i in range(24)]
        for failure_stage in ("translate_subtitles", "review_subtitle_translation"):
            with self.subTest(stage=failure_stage):
                def request(system, body, *args, **kwargs):
                    items = [{"id": c["id"], "text": "你好", "aligned": True} for c in body["cues"]]
                    if body["task"] == failure_stage and len(items) > 3:
                        if failure_stage == "translate_subtitles":
                            items.pop()
                        else:
                            items[0]["aligned"] = False
                    return {"translations": items}

                with patch.object(subtitle_ai, "_request_json", side_effect=request):
                    result = translation.translate_subtitle_lines(lines, "Chinese", api_key="synthetic")
                self.assertEqual(result, [(s, e, "你好", who) for s, e, _, who in lines])

    def test_persistent_bad_output_has_bounded_splits_and_never_exports(self):
        lines = [(i, i + 1, "Hello", "S1") for i in range(24)]
        with patch.object(translation, "MAX_BATCH_SPLIT_DEPTH", 2), \
             patch.object(subtitle_ai, "_request_json", return_value={"translations": []}) as request:
            with self.assertRaisesRegex(translation.SubtitleTranslationError, "第 1–6 条"):
                translation.translate_subtitle_lines(lines, "Chinese", api_key="synthetic")
        self.assertEqual(request.call_count, 6)
        self.assertTrue(all(c.args[1]["task"] == "translate_subtitles" for c in request.call_args_list))

    def test_network_failures_retry_without_splitting(self):
        lines = [(i, i + 1, "Hello", "S1") for i in range(24)]
        with patch.object(subtitle_ai, "_request_json", side_effect=subtitle_ai.SubtitleAIError("连接失败")) as request:
            with self.assertRaisesRegex(translation.SubtitleTranslationError, "连接失败"):
                translation.translate_subtitle_lines(lines, "Chinese", api_key="synthetic")
        self.assertEqual(request.call_count, 2)
        self.assertTrue(all(len(c.args[1]["cues"]) == 24 for c in request.call_args_list))

    def test_permanent_api_failure_stops_retries_and_queued_batches(self):
        lines = [(i, i + 1, "Hello", "S1") for i in range(96)]
        with patch.object(subtitle_ai, "MAX_WORKERS", 1), \
             patch.object(subtitle_ai, "_request_json", side_effect=subtitle_ai.SubtitleAIError(
                 "HTTP 401", retryable=False)) as request:
            with self.assertRaisesRegex(translation.SubtitleTranslationError, "HTTP 401"):
                translation.translate_subtitle_lines(lines, "Chinese", api_key="synthetic")
        request.assert_called_once()

    def test_split_retries_share_the_original_deadline(self):
        lines = [(i, i + 1, "Hello", "S1") for i in range(24)]
        now, timeouts = [0.0], []

        def request(system, body, api_key, base_url, model, timeout, **kwargs):
            timeouts.append(timeout)
            now[0] += 0.4
            return {"translations": []}

        with patch.object(translation.time, "monotonic", side_effect=lambda: now[0]), \
             patch.object(subtitle_ai, "_request_json", side_effect=request):
            with self.assertRaisesRegex(translation.SubtitleTranslationError, "处理时间已达上限"):
                translation.translate_subtitle_lines(lines, "Chinese", api_key="synthetic", deadline=1.0)
        self.assertEqual(len(timeouts), 3)
        for actual, expected in zip(timeouts, (1.0, 0.6, 0.2)):
            self.assertAlmostEqual(actual, expected)

    def test_missing_key_deadline_and_request_failures_are_explicit(self):
        lines = [(0, 1, "Hello", "S1")]
        with patch.object(subtitle_ai, "_request_json") as request:
            for options in ({"api_key": ""}, {"api_key": "synthetic", "deadline": 0}):
                with self.assertRaises(translation.SubtitleTranslationError):
                    translation.translate_subtitle_lines(lines, "Chinese", **options)
            request.assert_not_called()
        with patch.object(subtitle_ai, "_request_json", side_effect=subtitle_ai.SubtitleAIError("测试超时")):
            with self.assertRaisesRegex(translation.SubtitleTranslationError, "测试超时"):
                translation.translate_subtitle_lines(lines, "Chinese", api_key="synthetic")


class SubtitleTranslationExportTests(unittest.TestCase):
    def test_selected_language_does_not_require_saved_paragraph_translations(self):
        with isolated_jobs_dir(), TestClient(main.app, base_url="http://127.0.0.1:8765") as client:
            auth = {security.SESSION_HEADER: security.TOKEN, "X-Transcriptor-DeepSeek-Key": "synthetic"}
            saved_variants = [None, {}, {"简体中文": {"texts": {}}},
                              {"English": {"texts": {"p0001": "Optional reference"}}}]
            for saved in saved_variants:
                job = make_job("independent")
                if saved is None:
                    job.pop("translations")
                else:
                    job["translations"] = saved
                save_job(job)
                before = load_job(job["id"])
                for language in ("简体中文", "English"):
                    calls = []

                    def request(system, body, *args, **kwargs):
                        calls.append(body["task"])
                        self.assertEqual(body["target_language"], language)
                        self.assertEqual(body["reference_translation"],
                                         ["Optional reference"]
                                         if (saved or {}).get(language, {}).get("texts", {}).get("p0001") else [])
                        return {"translations": [{"id": c["id"], "text": "Translated subtitle", "aligned": True}
                                                 for c in body["cues"]]}

                    with patch.object(subtitle_ai, "_request_json", side_effect=request):
                        for ext in ("srt", "vtt"):
                            with self.subTest(saved=saved, language=language, ext=ext):
                                params = {"smart_subtitles": "false", "subtitle_format": ext,
                                          "translation_language": language}
                                response = client.get("/api/jobs/independent/subtitles/dual", params=params, headers=auth)
                                self.assertEqual(response.status_code, 200, response.text)
                                data = response.json()
                                self.assertEqual(data["language"], language)
                                self.assertIn("Translated subtitle", data["translation"])
                                timestamps = lambda text: [s for s in text.splitlines() if "-->" in s]
                                self.assertEqual(timestamps(data["original"]), timestamps(data["translation"]))
                                single = client.get(f"/api/jobs/independent/export.{ext}", params=params, headers=auth)
                                self.assertEqual(single.status_code, 200, single.text)
                                self.assertIn("Translated subtitle", single.text)
                                self.assertEqual(load_job(job["id"]), before)
                    self.assertEqual(calls, ["translate_subtitles", "review_subtitle_translation"] * 4)

                with patch.object(subtitle_ai, "_request_json") as request:
                    original = client.get("/api/jobs/independent/export.srt", params={
                        "include_translation": "false", "translation_language": "English",
                    }, headers=auth)
                    self.assertEqual(original.status_code, 200, original.text)
                    self.assertNotIn("Translated subtitle", original.text)
                    request.assert_not_called()

    def test_missing_key_reports_subtitle_translation_error_without_full_translation(self):
        with isolated_jobs_dir(), TestClient(main.app, base_url="http://127.0.0.1:8765") as client:
            save_job(make_job("no-key"))
            with patch.object(subtitle_ai, "_request_json") as request:
                response = client.get("/api/jobs/no-key/subtitles/dual", params={
                    "translation_language": "简体中文", "smart_subtitles": "false",
                }, headers={security.SESSION_HEADER: security.TOKEN})
                self.assertEqual(response.status_code, 502, response.text)
                self.assertIn("API Key", response.json()["detail"])
                request.assert_not_called()

    def test_failed_translation_or_review_blocks_all_formats_and_preserves_files(self):
        with isolated_jobs_dir() as (_, jobs), TestClient(main.app, base_url="http://127.0.0.1:8765") as client:
            job = make_job("alignment")
            save_job(job)
            before = load_job(job["id"])
            folder = jobs / job["id"]
            old_file = folder / "transcript.srt"
            old_file.write_text("existing file")
            auth = {security.SESSION_HEADER: security.TOKEN, "X-Transcriptor-DeepSeek-Key": "synthetic"}
            for failure in ("translate_subtitles", "review_subtitle_translation"):
                def request(system, body, *args, **kwargs):
                    if body["task"] == failure:
                        return {"translations": []}
                    return {"translations": [{"id": c["id"], "text": "新的译文", "aligned": True} for c in body["cues"]]}
                with patch.object(subtitle_ai, "_request_json", side_effect=request):
                    for path in ("export.srt", "export.vtt", "subtitles/dual"):
                        response = client.get(f"/api/jobs/alignment/{path}", params={
                            "smart_subtitles": "false", "translation_language": "简体中文",
                        }, headers=auth)
                        self.assertEqual(response.status_code, 502, response.text)
                        self.assertIn("未完成", response.json()["detail"])
                        self.assertEqual(old_file.read_text(), "existing file")
                        self.assertFalse((folder / "transcript.vtt").exists())
                        self.assertEqual(load_job(job["id"]), before)

    def test_translation_only_exports_pair_every_cue_without_smart_segmentation(self):
        with isolated_jobs_dir(), TestClient(main.app, base_url="http://127.0.0.1:8765") as client:
            job = make_job("paired", text="But they are built beyond chips. This is a broader system.")
            job["translations"] = {"Chinese": {"texts": {"p0001": "旧的错误译文"}}}
            save_job(job)
            def request(system, body, *args, **kwargs):
                self.assertIn(body["task"], {"translate_subtitles", "review_subtitle_translation"})
                return {"translations": [{"id": c["id"], "text": f"字幕{c['id']}", "aligned": True} for c in body["cues"]]}
            auth = {security.SESSION_HEADER: security.TOKEN, "X-Transcriptor-DeepSeek-Key": "synthetic"}
            with patch.object(subtitle_ai, "_request_json", side_effect=request):
                for ext in ("srt", "vtt"):
                    dual = client.get("/api/jobs/paired/subtitles/dual", params={"smart_subtitles": "false", "subtitle_format": ext}, headers=auth)
                    self.assertEqual(dual.status_code, 200, dual.text)
                    data = dual.json()
                    timestamps = lambda text: [s for s in text.splitlines() if "-->" in s]
                    self.assertEqual(timestamps(data["original"]), timestamps(data["translation"]))
                    self.assertEqual(len(re.findall("字幕", data["translation"])), len(timestamps(data["original"])))
                    single = client.get(f"/api/jobs/paired/export.{ext}", headers=auth)
                    self.assertEqual(single.status_code, 200, single.text)
                    self.assertEqual(timestamps(single.text), timestamps(data["original"]))
                    self.assertNotIn("旧的错误译文", single.text)
            with patch.object(subtitle_ai, "_request_json") as request:
                original = client.get("/api/jobs/paired/export.srt?include_translation=false", headers=auth)
                self.assertEqual(original.status_code, 200)
                request.assert_not_called()

    def test_concurrent_job_edit_rejects_stale_dual_result(self):
        with isolated_jobs_dir(), TestClient(main.app, base_url="http://127.0.0.1:8765") as client:
            job = make_job("changed")
            save_job(job)
            def translate(lines, *args, **kwargs):
                changed = copy.deepcopy(job)
                changed["title"] = "Edited during export"
                save_job(changed)
                return [(s, e, "新译文", who) for s, e, _, who in lines]
            with patch.object(main, "translate_subtitle_lines", side_effect=translate):
                result = client.get("/api/jobs/changed/subtitles/dual", params={
                    "smart_subtitles": "false", "translation_language": "简体中文",
                }, headers={security.SESSION_HEADER: security.TOKEN})
            self.assertEqual(result.status_code, 409)
            self.assertEqual(load_job(job["id"])["title"], "Edited during export")


if __name__ == "__main__":
    unittest.main()
