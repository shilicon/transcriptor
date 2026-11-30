from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import main, security, subtitle_ai
from app.utils import save_job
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


class SmartSubtitleTests(unittest.TestCase):
    def _run(self, content: str, api_key: str = "sk-synthetic"):
        calls = []

        def handle(request):
            calls.append(json.loads(request.content))
            return httpx.Response(
                200,
                request=request,
                json=_success(content),
            )

        transport = httpx.MockTransport(handle)
        real_client = httpx.Client

        def mock_client(*args, **kwargs):
            return real_client(*args, transport=transport, **kwargs)

        with patch.object(subtitle_ai.httpx, "Client", side_effect=mock_client):
            result = subtitle_ai.smart_subtitle_lines(
                subtitle_job(),
                max_words=5,
                api_key=api_key,
                base_url="https://api.deepseek.com",
                model="deepseek-flash",
            )
        return calls, result

    def test_ai_groups_fragments_and_repairs_orphan_line(self):
        calls, result = self._run(json.dumps({"breaks": [1, 5, 10]}))
        self.assertEqual(len(calls), 1)
        system = calls[0]["messages"][0]["content"]
        self.assertIn("at most 5 English words", system)
        self.assertIn("at most 70 characters including spaces", system)
        self.assertIn("after a comma", system)
        self.assertEqual(calls[0]["thinking"], {"type": "disabled"})
        self.assertEqual(len(result), 3)
        self.assertTrue(all(len(line[2].split()) <= 5 for line in result))
        self.assertTrue(all(len(line[2].split()) >= 3 for line in result))

    def test_without_key_uses_word_aware_fallback(self):
        calls, result = self._run("", api_key="")
        self.assertEqual(calls, [])
        self.assertTrue(all(len(line[2].split()) <= 5 for line in result))
        self.assertEqual(len(result), 3)

    def test_clause_after_comma_merges_with_following_not_previous(self):
        lines = [
            (0.0, 1.0, "technology that was not in the IC,", "S1"),
            (1.0, 2.0, "but it", "S1"),
            (2.0, 3.0, "was focused on things like automotive", "S1"),
        ]
        groups = subtitle_ai._repair_groups(
            [[0], [1], [2]],
            lines,
            max_words=10,
            max_chars=70,
        )
        self.assertEqual(groups, [[0], [1, 2]])

    def test_character_limit_is_enforced_in_fallback(self):
        with patch.object(
            subtitle_ai.httpx,
            "Client",
            side_effect=AssertionError("fallback should not call AI"),
        ):
            result = subtitle_ai.smart_subtitle_lines(
                subtitle_job(),
                max_words=20,
                max_chars=50,
                api_key="",
            )
        self.assertTrue(all(len(line[2].split("\n")[0]) <= 50 for line in result))

    def test_invalid_ai_plan_falls_back(self):
        calls, result = self._run(json.dumps({"breaks": [99]}))
        self.assertEqual(len(calls), 1)
        self.assertTrue(all(len(line[2].split()) <= 5 for line in result))
        self.assertEqual(len(result), 3)

    def test_cjk_source_is_not_sent_to_ai(self):
        calls, result = self._run(
            json.dumps({"breaks": [2]}),
            api_key="sk-synthetic",
        )
        # The English fixture is still sent; use a separate CJK job below.
        self.assertEqual(len(calls), 1)
        cjk_job = {
            "segments": [
                {"start": 0, "end": 1, "text": "中文第一句。", "speaker_id": "S1"},
                {"start": 1, "end": 2, "text": "中文第二句。", "speaker_id": "S1"},
            ],
            "paragraphs": [],
            "translations": {},
        }
        with patch.object(
            subtitle_ai.httpx,
            "Client",
            side_effect=AssertionError("CJK must not call AI"),
        ):
            cjk = subtitle_ai.smart_subtitle_lines(
                cjk_job,
                max_words=5,
                api_key="sk-synthetic",
            )
        self.assertEqual(len(cjk), 2)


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

            def fake_lines(export_job, max_words, max_chars, api_key, base_url, model):
                return [
                    (0.0, 1.0, "Hello\n你好", "S1"),
                    (1.0, 2.0, "World\n世界", "S1"),
                ]

            with patch.object(main, "smart_subtitle_lines", side_effect=fake_lines):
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
            self.assertEqual(payload["language"], "English")
            self.assertIn("Hello", payload["original"])
            self.assertIn("你好", payload["translation"])
            self.assertNotIn("你好", payload["original"])
            self.assertNotIn("Hello", payload["translation"])
            self.assertIn("00:00:00,000 --> 00:00:01,000", payload["original"])
            self.assertIn("00:00:00,000 --> 00:00:01,000", payload["translation"])
            self.assertIn("00:00:01,000 --> 00:00:02,000", payload["original"])
            self.assertIn("00:00:01,000 --> 00:00:02,000", payload["translation"])

    def test_dual_export_requires_translation(self):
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


class SmartSubtitleExportTests(unittest.TestCase):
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

            def fake_lines(export_job, max_words, max_chars, api_key, base_url, model):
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

            with patch.object(main, "smart_subtitle_lines", side_effect=fake_lines):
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
            self.assertEqual(captured["max_words"], 7)
            self.assertEqual(captured["max_chars"], 65)
            self.assertEqual(captured["api_key"], "sk-synthetic")
            self.assertIn("one two three", response.text)
            self.assertIn("four five six", response.text)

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
