from __future__ import annotations

import json
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import main, security, subtitle_ai
from app.utils import job_lock, load_job, save_job
from tests.support import isolated_jobs_dir, make_job


WORDS = [
    "one", "two", "three", "four", "five",
    "six", "seven", "eight", "nine", "ten",
    "eleven", "twelve", "thirteen", "fourteen", "fifteen",
]


def subtitle_job() -> dict:
    return {
        "segments": [
            {
                "start": index * 1.0,
                "end": index * 1.0 + 0.7,
                "text": word,
                "speaker_id": "S1",
            }
            for index, word in enumerate(WORDS)
        ],
        "paragraphs": [],
        "translations": {},
    }


def _success(content: str) -> dict:
    return {
        "choices": [
            {
                "finish_reason": "stop",
                "message": {"content": content},
            }
        ]
    }


def cadence_job() -> dict:
    return {"segments": [
        {"start": 33.9, "end": 38.86, "speaker_id": "S2",
         "text": "What I'd say is that the association that you have with Cadence is the old Cadence."},
        {"start": 39.24, "end": 42.76, "speaker_id": "S2",
         "text": "And that Cadence has been evolving over time."},
    ]}


def cue_plan(breaks, job=None):
    words = subtitle_ai._words(subtitle_ai.export_subtitle_lines(job or cadence_job(), split=False), 70)
    return {"cues": [subtitle_ai._text(words[start:end])
                     for start, end in subtitle_ai._groups(breaks, len(words))]}


class SubtitleRequestTests(unittest.TestCase):
    def test_http_errors_distinguish_retryable_service_failures_from_configuration(self):
        real_client = httpx.Client
        for status in (400, 401, 402, 403, 404, 422, 429, 500, 503):
            with self.subTest(status=status):
                transport = httpx.MockTransport(lambda request: httpx.Response(status, json={}))
                with patch.object(subtitle_ai.httpx, "Client", side_effect=lambda *a, **kw:
                                  real_client(*a, transport=transport, **kw)):
                    with self.assertRaises(subtitle_ai.SubtitleAIError) as caught:
                        subtitle_ai._request_json("JSON", {}, "synthetic", "https://example.test", "test", 10,
                                                  max_tokens=100)
                self.assertEqual(caught.exception.retryable, status == 429 or status >= 500)
                self.assertFalse(caught.exception.split_batch)
                self.assertIn(str(status), str(caught.exception))

    def test_invalid_truncated_and_empty_content_can_be_retried_with_smaller_batches(self):
        real_client = httpx.Client
        truncated = _success('{"translations":[]}')
        truncated["choices"][0]["finish_reason"] = "length"
        for response in (_success('{"translations":['), _success(""), truncated):
            with self.subTest(response=response):
                transport = httpx.MockTransport(lambda request: httpx.Response(200, json=response))
                with patch.object(subtitle_ai.httpx, "Client", side_effect=lambda *a, **kw:
                                  real_client(*a, transport=transport, **kw)):
                    with self.assertRaises(subtitle_ai.SubtitleAIError) as caught:
                        subtitle_ai._request_json("JSON", {}, "synthetic", "https://example.test", "test", 10,
                                                  max_tokens=100)
                self.assertTrue(caught.exception.retryable)
                self.assertTrue(caught.exception.split_batch)


class SmartSubtitleTests(unittest.TestCase):
    def _run(self, job=None, responses=None, api_key="sk-synthetic", **kwargs):
        calls = []
        report = {}
        responses = list(responses or [cue_plan([5, 12, 16])] * 2)
        real_client = httpx.Client

        def handle(request):
            calls.append(json.loads(request.content))
            value = responses[min(len(calls) - 1, len(responses) - 1)]
            if callable(value):
                value = value(json.loads(calls[-1]["messages"][1]["content"]))
            content = value if isinstance(value, str) else json.dumps(value)
            return httpx.Response(200, request=request, json=_success(content))

        transport = httpx.MockTransport(handle)
        with patch.object(subtitle_ai.httpx, "Client", side_effect=lambda *a, **kw:
                          real_client(*a, transport=transport, **kw)):
            result = subtitle_ai.smart_subtitle_lines(
                job or cadence_job(), api_key=api_key, report=report, **kwargs,
            )
        return calls, result, report

    def test_ai_can_move_break_inside_the_old_32_character_fragment(self):
        calls, result, report = self._run()
        self.assertEqual([line[2] for line in result], [
            "What I'd say is that",
            "the association that you have with Cadence",
            "is the old Cadence.",
            "And that Cadence has been evolving over time.",
        ])
        self.assertEqual(len(calls), 2)
        body = json.loads(calls[0]["messages"][1]["content"])
        self.assertNotIn("words", body)
        self.assertEqual(body["sections"][0]["speaker"], "S2")
        self.assertEqual(body["text"], " ".join(s["text"] for s in cadence_job()["segments"]))
        self.assertEqual(report["mode"], "ai")
        self.assertEqual(report["reviewed_batches"], 1)
        self.assertAlmostEqual(result[0][0], 33.9)
        self.assertAlmostEqual(result[-1][1], 42.76)

    def test_review_repairs_semantically_bad_but_length_valid_plan(self):
        calls, result, report = self._run(responses=[
            cue_plan([14, 16]), cue_plan([5, 12, 16]),
        ])
        review = json.loads(calls[1]["messages"][1]["content"])
        self.assertEqual(review["task"], "review")
        self.assertTrue(review["proposed_cues"][0]["text"].endswith("is the"))
        self.assertEqual(result[2][2], "is the old Cadence.")
        self.assertEqual(report["mode"], "ai")

    def test_review_failure_keeps_valid_plan_and_is_visible(self):
        _, result, report = self._run(responses=[cue_plan([12, 16]), "invalid", "invalid"])
        self.assertEqual(result[1][2], "is the old Cadence.")
        self.assertEqual(report["mode"], "partial")
        self.assertEqual(report["fallback_batches"], 0)
        self.assertEqual(report["reviewed_batches"], 0)
        self.assertTrue(report["errors"])

    def test_invalid_json_is_retried_then_falls_back(self):
        calls, result, report = self._run(responses=["not JSON"])
        self.assertEqual(len(calls), 2)
        self.assertIn("previous_error", json.loads(calls[1]["messages"][1]["content"]))
        self.assertEqual(report["mode"], "fallback")
        self.assertEqual(result[0][2], "What I'd say is that")

    def test_invalid_plan_is_not_silently_accepted(self):
        for plan in [{}, {"breaks": [12, 16]}, {"cues": [True]},
                     {"cues": [""]}, {"cues": ["Rewritten text."]},
                     cue_plan([16]), {"cues": []},
                     {"cues": cue_plan([12, 16])["cues"][:-1]},
                     {"cues": cue_plan([12, 16])["cues"] * 2},
                     {"cues": list(reversed(cue_plan([12, 16])["cues"]))}]:
            with self.subTest(plan=plan):
                _, result, report = self._run(responses=[plan])
                self.assertEqual(report["mode"], "fallback")
                self.assertTrue(all(len(line[2]) <= 70 for line in result))

    def test_only_oversized_cue_is_repaired_with_length_checked_choices(self):
        def choose(body):
            self.assertEqual(body["task"], "split_overlong_cue")
            self.assertEqual(body["text"], cadence_job()["segments"][0]["text"])
            for option in body["options"]:
                self.assertLessEqual(len(option["first_cue"]), 70)
                self.assertLessEqual(len(option["following_text"]), 70)
            return {"choice": next(option["choice"] for option in body["options"]
                                   if option["first_cue"] == "What I'd say is that")}

        calls, lines, report = self._run(responses=[
            cue_plan([16]), choose, cue_plan([5, 12, 16]),
        ])
        review = json.loads(calls[2]["messages"][1]["content"])
        self.assertEqual(review["task"], "review")
        self.assertEqual(review["proposed_cues"][-1]["text"],
                         cadence_job()["segments"][-1]["text"])
        self.assertTrue(all(cue["characters"] <= 70 for cue in review["proposed_cues"]))
        self.assertEqual(report["mode"], "ai")
        self.assertEqual(report["errors"], [])
        self.assertEqual(lines[0][2], "What I'd say is that")

    def test_invalid_local_repair_choice_is_not_accepted(self):
        for choice in [True, 0, 999, "1", None]:
            with self.subTest(choice=choice):
                _, _, report = self._run(responses=[
                    cue_plan([16]), {"choice": choice},
                    cue_plan([16]), {"choice": choice},
                ])
                self.assertEqual(report["mode"], "fallback")
                self.assertIn("断点", report["message"])

    def test_review_repair_failure_preserves_original_valid_ai_plan(self):
        _, lines, report = self._run(responses=[
            cue_plan([5, 12, 16]), cue_plan([16]), {"choice": 0},
            cue_plan([16]), {"choice": 0},
        ])
        self.assertEqual([line[2] for line in lines], cue_plan([5, 12, 16])["cues"])
        self.assertEqual(report["mode"], "partial")
        self.assertEqual(report["ai_batches"], 1)
        self.assertEqual(report["reviewed_batches"], 0)
        self.assertEqual(report["fallback_batches"], 0)

    def test_long_cue_repair_can_take_multiple_steps_without_losing_text(self):
        job = {"segments": [{"start": 0, "end": 10, "speaker_id": "S1",
                             "text": " ".join(f"word{i}" for i in range(40))}]}
        words = subtitle_ai._words(subtitle_ai.export_subtitle_lines(job, split=False), 70)
        def choose(system, body, *args, **kwargs):
            for option in body["options"]:
                self.assertLessEqual(len(option["first_cue"]), 70)
            return {"choice": body["options"][-1]["choice"]}
        with patch.object(subtitle_ai, "_request_json", side_effect=choose) as request:
            breaks = subtitle_ai._repair_long_cues(
                words, [], 70, {}, "synthetic", "", "", float("inf"))
        self.assertGreater(request.call_count, 1)
        subtitle_ai._validate_breaks({"breaks": breaks}, words, 70)
        self.assertEqual(" ".join(subtitle_ai._text(words[a:b])
                                  for a, b in subtitle_ai._groups(breaks, len(words))),
                         job["segments"][0]["text"])

    def test_cue_alignment_allows_whitespace_but_rejects_word_or_punctuation_changes(self):
        plan = cue_plan([5, 12, 16])
        plan["cues"][0] = "  What  I'd\nsay is that "
        _, lines, report = self._run(responses=[plan])
        self.assertEqual(report["mode"], "ai")
        self.assertEqual(lines[0][2], "What I'd say is that")
        for changed in ["is the old Cadence", "is the new Cadence."]:
            plan = cue_plan([5, 12, 16])
            plan["cues"][2] = changed
            _, _, report = self._run(responses=[plan])
            self.assertEqual(report["mode"], "fallback")

    def test_fallback_prefers_comma_over_splitting_a_noun_phrase(self):
        job = {"segments": [{"start": 161.78, "end": 167.08, "speaker_id": "S1",
                             "text": "So essentially, those two areas are not parallel sessions or parallel tracks."}]}
        _, lines, _ = self._run(job, api_key="")
        self.assertEqual([line[2] for line in lines], [
            "So essentially,", "those two areas are not parallel sessions or parallel tracks.",
        ])

    def test_ai_can_split_across_old_source_segments_at_semantic_boundaries(self):
        job = {"segments": [
            {"start": 170, "end": 174, "speaker_id": "S2",
             "text": "certainly there's like a hierarchy"},
            {"start": 174, "end": 183, "speaker_id": "S2",
             "text": "of, you know, and in Cadence we have this full representation of tools to design these"},
            {"start": 183, "end": 184, "speaker_id": "S2", "text": "technologies."},
        ]}
        cues = ["certainly there's like a hierarchy of, you know,",
                "and in Cadence we have this full representation of tools",
                "to design these technologies."]
        _, lines, report = self._run(job, responses=[{"cues": cues}])
        self.assertEqual(report["mode"], "ai")
        self.assertEqual([line[2] for line in lines], cues)
        self.assertEqual(" ".join(cues), " ".join(s["text"] for s in job["segments"]))

    def test_truncated_response_is_rejected_even_if_json_parses(self):
        data = _success(json.dumps(cue_plan([12, 16])))
        data["choices"][0]["finish_reason"] = "length"
        with patch.object(subtitle_ai.httpx, "Client") as client:
            response = client.return_value.__enter__.return_value.post.return_value
            response.status_code = 200
            response.json.return_value = data
            report = {}
            result = subtitle_ai.smart_subtitle_lines(cadence_job(), api_key="synthetic", report=report)
        self.assertEqual(report["mode"], "fallback")
        self.assertIn("截断", report["message"])
        self.assertEqual(result[0][2], "What I'd say is that")

    def test_without_key_does_not_call_ai(self):
        calls, result, report = self._run(api_key="")
        self.assertEqual(calls, [])
        self.assertEqual(report["mode"], "fallback")
        self.assertIn("未配置", report["message"])
        self.assertTrue(all(len(line[2]) <= 70 for line in result))

    def test_character_limit_and_soft_word_target(self):
        job = {"segments": [{"start": 0, "end": 5, "speaker_id": "S1",
                             "text": "one two three four five six seven eight nine ten eleven"}]}
        _, result, _ = self._run(job, api_key="", max_words=5)
        self.assertEqual(len(result), 1)
        self.assertGreater(len(result[0][2].split()), 5)
        _, result, _ = self._run(job, api_key="", max_chars=50)
        self.assertGreater(len(result), 1)
        self.assertTrue(all(len(line[2]) <= 50 for line in result))

    def test_fallback_preserves_sentence_tails_and_short_replies(self):
        job = {"segments": [
            {"start": 167.08, "end": 168.34, "speaker_id": "S1", "text": "They're kind of combined together."},
            {"start": 168.34, "end": 169.34, "speaker_id": "S2", "text": "Yeah, they are."},
            {"start": 169.34, "end": 170.34, "speaker_id": "S2", "text": "They are."},
        ]}
        _, result, _ = self._run(job, api_key="")
        self.assertEqual([line[2] for line in result], [s["text"] for s in job["segments"]])
        self.assertEqual([line[3] for line in result], ["S1", "S2", "S2"])
        self.assertEqual(result[0][:2], (167.08, 168.34))

    def test_speaker_and_pause_boundaries_are_enforced_even_when_ai_omits_them(self):
        for speaker, start in [("S2", 1), ("S1", 4)]:
            job = {"segments": [
                {"start": 0, "end": 1, "speaker_id": "S1", "text": "We agree."},
                {"start": start, "end": start + 1, "speaker_id": speaker, "text": "Yes."},
            ]}
            calls, result, report = self._run(job, responses=[cue_plan([], job)])
            self.assertEqual(report["mode"], "ai")
            self.assertEqual(len(result), 2)
            self.assertEqual([line[2] for line in result], ["We agree.", "Yes."])
            self.assertEqual(result[1][3], speaker)
            review = json.loads(calls[1]["messages"][1]["content"])
            self.assertEqual([cue["text"] for cue in review["proposed_cues"]],
                             ["We agree.", "Yes."])
            body = json.loads(calls[0]["messages"][1]["content"])
            self.assertEqual([s["text"] for s in body["sections"]], ["We agree.", "Yes."])
        _, result, report = self._run(job, responses=[cue_plan([2], job)])
        self.assertEqual(report["mode"], "ai")
        self.assertEqual([line[2] for line in result], ["We agree.", "Yes."])

    def test_a_bad_batch_does_not_discard_good_batches(self):
        job = {"segments": [
            {"start": i * 60, "end": i * 60 + 3, "speaker_id": "S1", "text": text}
            for i, text in enumerate(["Good batch one.", "Broken batch two.", "Good batch three."])
        ]}
        real_client = httpx.Client
        calls = []
        def handle(request):
            body = json.loads(json.loads(request.content)["messages"][1]["content"])
            calls.append(body)
            content = "invalid" if body["text"].startswith("Broken") else json.dumps({"cues": [body["text"]]})
            return httpx.Response(200, request=request, json=_success(content))
        with patch.object(subtitle_ai.httpx, "Client", side_effect=lambda *a, **kw:
                          real_client(*a, transport=httpx.MockTransport(handle), **kw)):
            report = {}
            result = subtitle_ai.smart_subtitle_lines(job, api_key="synthetic", report=report)
        self.assertEqual(report["mode"], "partial")
        self.assertEqual(report["ai_batches"], 2)
        self.assertEqual(report["fallback_batches"], 1)
        self.assertEqual(report["reviewed_batches"], 2)
        self.assertEqual([line[2] for line in result], [s["text"] for s in job["segments"]])
        first = next(c for c in calls if c["text"].startswith("Good batch one"))
        self.assertIn("Broken batch", first["context"]["after"])

    def test_long_input_is_bounded_with_no_missing_or_repeated_words(self):
        job = {"segments": [{"start": i, "end": i + 1, "speaker_id": "S1",
                             "text": f"word{i}"} for i in range(600)]}
        _, result, _ = self._run(job, api_key="")
        self.assertEqual(" ".join(line[2] for line in result), " ".join(s["text"] for s in job["segments"]))
        source = subtitle_ai.export_subtitle_lines(job, split=False)
        words = subtitle_ai._words(source, 70)
        for start, end in subtitle_ai._batches(words):
            self.assertLessEqual(end - start, subtitle_ai.BATCH_WORDS)
            self.assertLessEqual(words[end - 1].end - words[start].start, subtitle_ai.BATCH_SECONDS)
        self.assertEqual(result[0][0], 0)
        self.assertEqual(result[-1][1], 600)

    def test_deadline_falls_back_without_calling_ai(self):
        with patch.object(subtitle_ai, "EXPORT_AI_SECONDS", 0):
            calls, _, report = self._run()
        self.assertEqual(calls, [])
        self.assertEqual(report["mode"], "fallback")
        self.assertIn("时间", report["message"])

    def test_extremely_long_token_still_obeys_character_limit(self):
        token = "x" * 180
        job = {"segments": [{"start": 0, "end": 10, "speaker_id": "S1",
                             "text": f"This is {token} done."}]}
        _, result, _ = self._run(job, api_key="", max_chars=50)
        self.assertTrue(all(len(line[2]) <= 50 for line in result))
        self.assertEqual("".join(line[2].replace(" ", "") for line in result), f"Thisis{token}done.")

    def test_final_plan_ignores_saved_paragraph_translations(self):
        job = make_job("translated", text="Alpha beta gamma. Delta epsilon zeta.")
        translated = "第一段完整翻译。第二段完整翻译。"
        job["translations"] = {"Chinese": {"texts": {"p0001": translated}}}
        _, lines, report = self._run(job, responses=[cue_plan([3], job)])
        original, translation = main.split_bilingual_lines(lines)
        self.assertEqual(report["mode"], "ai")
        self.assertEqual(translation, [])
        self.assertEqual(len(original), 2)
        self.assertEqual(" ".join(line[2] for line in original), job["segments"][0]["text"])

    def test_cjk_source_is_not_sent_to_ai_and_reports_skip(self):
        job = {"segments": [{"start": 0, "end": 1, "text": "中文第一句。", "speaker_id": "S1"}]}
        calls, result, report = self._run(job)
        self.assertEqual(calls, [])
        self.assertEqual(report["mode"], "skipped")
        self.assertEqual(result[0][2], "中文第一句。")


class DualSubtitleExportTests(unittest.TestCase):
    def test_dual_export_keeps_identical_cue_timings(self):
        with isolated_jobs_dir():
            job_id = "dual-subtitle"
            job = make_job(job_id, "done")
            job["translations"] = {
                "English": {
                    "texts": {"p0001": "你好，世界。"},
                }
            }
            save_job(job)

            def fake_lines(export_job, max_words, max_chars, api_key, base_url, model, report, remove_fillers=False, on_progress=None, deadline=None):
                report.update(mode="partial", message="部分使用规则分行。")
                return [
                    (0.0, 1.0, "Hello", "S1"),
                    (1.0, 2.0, "World", "S1"),
                ]

            with (patch.object(main, "smart_subtitle_lines", side_effect=fake_lines),
                  patch.object(main, "translate_subtitle_lines", return_value=[
                      (0.0, 1.0, "你好", "S1"), (1.0, 2.0, "世界", "S1")])):
                with TestClient(
                    main.app,
                    base_url="http://127.0.0.1:8765",
                ) as client:
                    response = client.get(
                        f"/api/jobs/{job_id}/subtitles/dual",
                        params={
                            "subtitle_format": "srt",
                            "translation_language": "English",
                            "max_words": "10",
                        },
                        headers={
                            security.SESSION_HEADER: security.TOKEN,
                            "X-Transcriptor-DeepSeek-Key": "sk-synthetic",
                        },
                    )

            self.assertEqual(response.status_code, 200)
            payload = response.json()
            self.assertEqual(payload["subtitle_report"]["mode"], "partial")
            self.assertEqual(payload["language"], "English")
            self.assertIn("Hello", payload["original"])
            self.assertIn("你好", payload["translation"])
            self.assertNotIn("你好", payload["original"])
            self.assertNotIn("Hello", payload["translation"])
            self.assertIn("00:00:00,000 --> 00:00:01,000", payload["original"])
            self.assertIn("00:00:00,000 --> 00:00:01,000", payload["translation"])
            self.assertIn("00:00:01,000 --> 00:00:02,000", payload["original"])
            self.assertIn("00:00:01,000 --> 00:00:02,000", payload["translation"])

    def test_dual_export_requires_target_language_when_no_saved_translation(self):
        with isolated_jobs_dir():
            job_id = "dual-no-translation"
            save_job(make_job(job_id, "done"))
            with TestClient(
                main.app,
                base_url="http://127.0.0.1:8765",
            ) as client:
                response = client.get(
                    f"/api/jobs/{job_id}/subtitles/dual",
                    params={"subtitle_format": "srt"},
                    headers={security.SESSION_HEADER: security.TOKEN},
                )
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()["detail"], "请选择字幕翻译语言。")


class SmartSubtitleExportTests(unittest.TestCase):
    def test_ai_export_releases_lock_and_rejects_results_after_an_edit(self):
        with isolated_jobs_dir() as (_, jobs):
            job_id = "edited-during-export"
            save_job(make_job(job_id, "done"))
            edited = threading.Event()

            def edit():
                with job_lock(job_id):
                    job = load_job(job_id)
                    job["paragraphs"][0]["text"] = "Newer user text."
                    save_job(job)
                edited.set()

            def fake_lines(*args, **kwargs):
                worker = threading.Thread(target=edit, daemon=True)
                worker.start()
                self.assertTrue(edited.wait(2), "AI export held the job lock")
                worker.join()
                return [(0.0, 1.0, "Stale text.", "S1")]

            with (patch.object(main, "smart_subtitle_lines", side_effect=fake_lines),
                  patch.object(main, "translate_subtitle_lines", return_value=[
                      (0.0, 1.0, "你好", "S1"), (1.0, 2.0, "世界", "S1")])):
                with TestClient(main.app, base_url="http://127.0.0.1:8765") as client:
                    response = client.get(
                        f"/api/jobs/{job_id}/export.srt",
                        params={"smart_subtitles": "true"},
                        headers={security.SESSION_HEADER: security.TOKEN},
                    )
            self.assertEqual(response.status_code, 409)
            self.assertFalse((jobs / job_id / "transcript.srt").exists())
            self.assertEqual(load_job(job_id)["paragraphs"][0]["text"], "Newer user text.")

    def test_export_passes_max_words_and_uses_grouped_lines(self):
        with isolated_jobs_dir():
            job_id = "smart-subtitle"
            job = make_job(job_id, "done")
            job["segments"] = [
                {
                    "start": index * 1.0,
                    "end": index * 1.0 + 0.7,
                    "text": word,
                    "speaker_id": "S1",
                }
                for index, word in enumerate(WORDS[:6])
            ]
            save_job(job)
            captured = {}

            def fake_lines(export_job, max_words, max_chars, api_key, base_url, model, report, remove_fillers=False, on_progress=None, deadline=None):
                report.update(mode="ai", message="AI 语义分行与复审已完成。")
                captured.update(
                    {
                        "max_words": max_words,
                        "max_chars": max_chars,
                        "api_key": api_key,
                        "base_url": base_url,
                        "model": model,
                    }
                )
                return [
                    (0.0, 3.0, "one two three", "S1"),
                    (3.0, 6.0, "four five six", "S1"),
                ]

            with (patch.object(main, "smart_subtitle_lines", side_effect=fake_lines),
                  patch.object(main, "translate_subtitle_lines", return_value=[
                      (0.0, 1.0, "你好", "S1"), (1.0, 2.0, "世界", "S1")])):
                with TestClient(
                    main.app,
                    base_url="http://127.0.0.1:8765",
                ) as client:
                    response = client.get(
                        f"/api/jobs/{job_id}/export.srt",
                        params={
                            "smart_subtitles": "true",
                            "max_words": "7",
                            "max_chars": "65",
                        },
                        headers={
                            security.SESSION_HEADER: security.TOKEN,
                            "X-Transcriptor-DeepSeek-Key": "sk-synthetic",
                        },
                    )
            self.assertEqual(response.status_code, 200)
            report = json.loads(response.headers["X-Transcriptor-Subtitle-Report"])
            self.assertEqual(report["mode"], "partial")  # fixture has no audio
            self.assertIn("时间对齐未完成", report["message"])
            self.assertEqual(captured["max_words"], 7)
            self.assertEqual(captured["max_chars"], 65)
            self.assertEqual(captured["api_key"], "sk-synthetic")
            self.assertIn("one two three", response.text)
            self.assertIn("four five six", response.text)

    def test_srt_and_vtt_report_actual_fallback_without_altering_file_format(self):
        with isolated_jobs_dir():
            save_job(make_job("fallback-report", "done"))
            with TestClient(main.app, base_url="http://127.0.0.1:8765") as client:
                for extension in ("srt", "vtt"):
                    response = client.get(
                        f"/api/jobs/fallback-report/export.{extension}",
                        params={"smart_subtitles": "true"},
                        headers={security.SESSION_HEADER: security.TOKEN},
                    )
                    self.assertEqual(response.status_code, 200)
                    report = json.loads(response.headers["X-Transcriptor-Subtitle-Report"])
                    self.assertEqual(report["mode"], "fallback")
                    self.assertEqual(report["fallback_batches"], 1)
                    self.assertIn("未配置", report["message"])
                    self.assertNotIn("AI", response.text)
                    self.assertIn("Original approved text", response.text)

    def test_export_rejects_invalid_max_words_before_writing(self):
        with isolated_jobs_dir() as (_, jobs):
            job_id = "smart-subtitle-invalid"
            save_job(make_job(job_id, "done"))
            with TestClient(
                main.app,
                base_url="http://127.0.0.1:8765",
            ) as client:
                response = client.get(
                    f"/api/jobs/{job_id}/export.srt",
                    params={"smart_subtitles": "true", "max_words": "0"},
                    headers={security.SESSION_HEADER: security.TOKEN},
                )
            self.assertEqual(response.status_code, 400)
            self.assertFalse((jobs / job_id / "transcript.srt").exists())

            with TestClient(
                main.app,
                base_url="http://127.0.0.1:8765",
            ) as client:
                response = client.get(
                    f"/api/jobs/{job_id}/export.srt",
                    params={"smart_subtitles": "true", "max_chars": "49"},
                    headers={security.SESSION_HEADER: security.TOKEN},
                )
            self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()
