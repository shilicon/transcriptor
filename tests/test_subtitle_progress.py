from __future__ import annotations

import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import main, security, subtitle_ai, subtitle_progress
from app.utils import save_job
from tests.support import isolated_jobs_dir, make_job


class SubtitleProgressTests(unittest.TestCase):
    def test_live_stages_for_single_and_dual_srt_vtt(self):
        with isolated_jobs_dir(), TestClient(main.app, base_url="http://127.0.0.1:8765") as client:
            job = make_job("progress", text="Um, we ship chips.")
            job["translations"] = {"Chinese": {"texts": {"p0001": "我们生产芯片。"}}}
            save_job(job)
            auth = {security.SESSION_HEADER: security.TOKEN}
            for remove_fillers in (True, False):
                for ext in ("srt", "vtt"):
                    for dual in (True, False):
                        with self.subTest(remove_fillers=remove_fillers, ext=ext, dual=dual):
                            export_id = str(uuid.uuid4())
                            progress_url = f"/api/jobs/progress/subtitle-progress/{export_id}"
                            self.assertEqual(client.get(progress_url).status_code, 401)
                            self.assertEqual(client.get(progress_url, headers=auth).json(), {"stage": "preparing"})
                            cleanup_started, cleanup_release = threading.Event(), threading.Event()
                            plan_started, plan_release = threading.Event(), threading.Event()
                            translation_started, translation_release = threading.Event(), threading.Event()
                            review_started, review_release = threading.Event(), threading.Event()

                            def request(system, body, *args, **kwargs):
                                if body["task"] == "remove_fillers":
                                    cleanup_started.set()
                                    self.assertTrue(cleanup_release.wait(5))
                                    return {"decisions": [{"id": c["id"], "remove": True}
                                                          for c in body["candidates"]]}
                                if body["task"] == "plan":
                                    plan_started.set()
                                    self.assertTrue(plan_release.wait(5))
                                if body["task"] in {"translate_subtitles", "review_subtitle_translation"}:
                                    started, release = ((translation_started, translation_release)
                                                        if body["task"] == "translate_subtitles"
                                                        else (review_started, review_release))
                                    started.set()
                                    self.assertTrue(release.wait(5))
                                    return {"translations": [{"id": c["id"], "text": "我们生产芯片", "aligned": True}
                                                             for c in body["cues"]]}
                                return {"cues": [s["text"] for s in body["sections"]]}

                            path = "subtitles/dual" if dual else f"export.{ext}"
                            with patch.object(subtitle_ai, "_request_json", side_effect=request), ThreadPoolExecutor(1) as pool:
                                future = pool.submit(client.get, f"/api/jobs/progress/{path}", params={
                                    "smart_subtitles": "true", "remove_fillers": str(remove_fillers).lower(),
                                    "subtitle_format": ext, "translation_language": "Chinese",
                                }, headers=auth | {"X-Transcriptor-Export-ID": export_id,
                                                   "X-Transcriptor-DeepSeek-Key": "synthetic"})
                                try:
                                    if remove_fillers:
                                        self.assertTrue(cleanup_started.wait(5))
                                        response = client.get(progress_url, headers=auth)
                                        self.assertEqual(response.json(), {"stage": "removing_fillers"})
                                        self.assertEqual(response.headers["Cache-Control"], "no-store")
                                        # Another export or job must never inherit this dialog's stage.
                                        for other in (f"/api/jobs/other/subtitle-progress/{export_id}",
                                                      f"/api/jobs/progress/subtitle-progress/{uuid.uuid4()}"):
                                            self.assertEqual(client.get(other, headers=auth).json(), {"stage": "preparing"})
                                        cleanup_release.set()
                                    self.assertTrue(plan_started.wait(5))
                                    self.assertEqual(client.get(progress_url, headers=auth).json(), {"stage": "segmenting"})
                                    self.assertEqual(cleanup_started.is_set(), remove_fillers)
                                    plan_release.set()
                                    self.assertTrue(translation_started.wait(5))
                                    self.assertEqual(client.get(progress_url, headers=auth).json(), {"stage": "translating_subtitles"})
                                    translation_release.set()
                                    self.assertTrue(review_started.wait(5))
                                    self.assertEqual(client.get(progress_url, headers=auth).json(), {"stage": "reviewing_subtitle_translation"})
                                finally:
                                    cleanup_release.set()
                                    plan_release.set()
                                    translation_release.set()
                                    review_release.set()
                                result = future.result(timeout=5)
                                self.assertEqual(result.status_code, 200, result.text)
                            self.assertEqual(client.get(progress_url, headers=auth).json(), {"stage": "rendering"})

    def test_skip_and_all_filler_text_do_not_report_segmentation(self):
        for text in ("这是中文。", "Um"):
            stages = []
            def request(system, body, *args, **kwargs):
                self.assertEqual(body["task"], "remove_fillers")
                return {"decisions": [{"id": c["id"], "remove": True} for c in body["candidates"]]}
            with patch.object(subtitle_ai, "_request_json", side_effect=request):
                subtitle_ai.smart_subtitle_lines(make_job("skip", text=text), remove_fillers=True,
                                                api_key="synthetic", on_progress=stages.append)
            self.assertNotIn("segmenting", stages)

    def test_failure_and_expiration_do_not_leave_stale_progress(self):
        export_id = uuid.uuid4()
        with self.assertRaises(RuntimeError):
            with subtitle_progress.track_progress("failure", export_id) as publish:
                publish("removing_fillers")
                raise RuntimeError("synthetic failure")
        self.assertEqual(subtitle_progress.get_stage("failure", export_id), "failed")
        with patch.object(subtitle_progress.time, "monotonic", return_value=float("inf")):
            self.assertEqual(subtitle_progress.get_stage("failure", export_id), "preparing")


if __name__ == "__main__":
    unittest.main()
