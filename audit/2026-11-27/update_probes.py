"""Independent update audit: synthetic data only, all HTTP transports mocked.

Print observations AND assert that recorded defects were actually reproduced.
These are audit reproductions, not assertions of the intended correct behavior.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
BOOT = tempfile.TemporaryDirectory(prefix="transcriptor-update-audit-")
os.environ["TRANSCRIPTOR_DATA_DIR"] = str(Path(BOOT.name) / "data")
os.environ["TRANSCRIPTOR_MODELS_DIR"] = str(Path(BOOT.name) / "models")
os.environ["TRANSCRIPTOR_SESSION_TOKEN"] = "synthetic-update-audit-token"
for key in ("TRANSCRIPTOR_PARENT_PID", "TRANSCRIPTOR_DEEPSEEK_API_KEY", "DEEPSEEK_API_KEY"):
    os.environ.pop(key, None)

import httpx
from fastapi.testclient import TestClient
from app import main, segmentation, translation
from app.utils import clear_job_deleted, is_job_deleted, job_dir, load_job, save_job, sentence_count
from app.formatting import build_paragraphs, split_segments_at_sentences
from tests.support import isolated_jobs_dir, make_job


def response(request, content):
    return httpx.Response(200, request=request, json={
        "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(content)}}]
    })


def mock_client(handler):
    real_client = httpx.Client
    transport = httpx.MockTransport(handler)
    return patch.object(httpx, "Client", side_effect=lambda *a, **kw: real_client(*a, transport=transport, **kw))


def translation_delete(first_status):
    with isolated_jobs_dir():
        job_id = f"translate-delete-{first_status}"
        paragraphs = [{"id": f"p{i:04d}", "start": i, "end": i + 1,
                       "speaker_id": "S1", "text": f"Synthetic source {i}."} for i in range(21)]
        save_job(make_job(job_id, paragraphs=paragraphs))
        calls = []

        def handle(request):
            payload = json.loads(request.content)
            user = payload["messages"][-1]["content"]
            batch = json.loads(user.split("\n\n", 1)[1])
            calls.append({"after_delete": is_job_deleted(job_id),
                          "phase": "review" if user.startswith("Translated") else "translation",
                          "ids": [i["id"] for i in batch]})
            if len(calls) == 1:
                main.delete_job(job_id)
                if first_status != 200:
                    return httpx.Response(first_status, request=request, json={"error": "synthetic"})
            return response(request, {"translations": [{"id": i["id"], "text": "Synthetic translation."} for i in batch]})

        # Construct TestClient before replacing httpx.Client, so only outbound model calls are intercepted.
        with TestClient(main.app, base_url="http://127.0.0.1:8765") as client:
            with mock_client(handle), patch.object(translation.time, "sleep"):
                result = client.post(f"/api/jobs/{job_id}/translate",
                                     headers={"X-Transcriptor-Token": main.security.TOKEN},
                                     json={"target_language": "English", "api_key": "synthetic-key",
                                           "base_url": "http://audit.invalid/v1", "model": "synthetic"})
        output = {"first_http_status": first_status, "route_status": result.status_code,
                  "calls": calls, "requests_after_delete": sum(i["after_delete"] for i in calls),
                  "directory_recreated": job_dir(job_id).exists()}
        assert result.status_code == 404 and output["requests_after_delete"] >= 3 and not output["directory_recreated"]
        clear_job_deleted(job_id)
        return output


def segmentation_delete(first_status):
    with isolated_jobs_dir():
        job_id = f"segment-delete-{first_status}"
        job = make_job(job_id)
        job["segments"] = [{"start": i, "end": i + 1, "speaker_id": "S1" if i < 16 else "S2",
                            "text": "Synthetic " + "source " * 160 + f"{i}."} for i in range(32)]
        job["speakers"].append({"id": "S2", "name": "Second synthetic speaker"})
        save_job(job)
        calls = []

        def handle(request):
            calls.append({"after_delete": is_job_deleted(job_id), "request_bytes": len(request.content)})
            if len(calls) == 1:
                main.delete_job(job_id)
                if first_status != 200:
                    return httpx.Response(first_status, request=request, json={"error": "synthetic"})
            return response(request, {"breaks": []})

        with TestClient(main.app, base_url="http://127.0.0.1:8765") as client:
            with mock_client(handle), patch.object(segmentation.time, "sleep"):
                result = client.post(f"/api/jobs/{job_id}/resegment",
                                     headers={"X-Transcriptor-Token": main.security.TOKEN},
                                     json={"api_key": "synthetic-key", "base_url": "http://audit.invalid/v1", "model": "synthetic"})
        output = {"first_http_status": first_status, "route_status": result.status_code,
                  "calls": calls, "requests_after_delete": sum(i["after_delete"] for i in calls),
                  "directory_recreated": job_dir(job_id).exists()}
        assert result.status_code == 404 and output["requests_after_delete"] >= 1 and not output["directory_recreated"]
        clear_job_deleted(job_id)
        return output


async def stream_file_response(file_response):
    messages = []
    async def send(message):
        messages.append(message)
    async def receive():
        return {"type": "http.disconnect"}
    await file_response({"type": "http", "method": "GET", "headers": [], "extensions": {},
                         "asgi": {"version": "3.0", "spec_version": "2.4"}}, receive, send)
    return b"".join(m.get("body", b"") for m in messages)


def export_overlap(extension):
    with isolated_jobs_dir():
        job_id = f"export-overlap-{extension}"
        job = make_job(job_id)
        marker = "SYNTHETIC_TRANSLATION_NOT_REQUESTED"
        job["translations"] = {"English": {"texts": {"p0001": marker}}}
        save_job(job)
        export = main.export_markdown if extension == "md" else main.export_docx
        first = export(job_id, include_translation=False, translation_language=None)
        first_bytes = Path(first.path).read_bytes()
        second = export(job_id, include_translation=True, translation_language="English")
        # FileResponse reads lazily after the route has returned. The interleaving is deterministic.
        delivered = asyncio.run(stream_file_response(first))
        if extension == "docx":
            from docx import Document
            extract = lambda content: "\n".join(p.text for p in Document(io.BytesIO(content)).paragraphs)
        else:
            extract = lambda content: content.decode()
        output = {"same_shared_path": first.path == second.path,
                  "translation_in_first_prepared_file": marker in extract(first_bytes),
                  "translation_in_first_delivered_body": marker in extract(delivered),
                  "delivered_sha256": hashlib.sha256(delivered).hexdigest()}
        assert output["same_shared_path"] and not output["translation_in_first_prepared_file"] and output["translation_in_first_delivered_body"]
        return output


def resegment_provenance():
    output = {}
    with isolated_jobs_dir():
        job_id = "edited-resegment"
        original = "Original ASR recording text."
        edited = "We discuss dynamics, dynamics today."
        save_job(make_job(job_id, text=original))
        main.update_paragraphs(job_id, main.ParagraphsUpdate(texts=[edited], speaker_ids=["S1"]))
        before = load_job(job_id)
        asyncio.run(main.resegment(job_id, main.ResegmentRequest(api_key="")))
        after = load_job(job_id)
        output["saved_manual_edit"] = {
            "before_text": before["paragraphs"][0]["text"],
            "before_raw_text": before["paragraphs"][0]["raw_text"],
            "before_manual_edited": before["paragraphs"][0]["manual_edited"],
            "after_text": after["paragraphs"][0]["text"],
            "after_raw_text": after["paragraphs"][0]["raw_text"],
            "after_manual_edited": after["paragraphs"][0]["manual_edited"],
            "raw_segments_unchanged": before["raw_segments"] == after["raw_segments"]}
        assert before["paragraphs"][0]["text"] != after["paragraphs"][0]["text"]
        assert after["paragraphs"][0]["raw_text"] == edited
        assert after["paragraphs"][0]["manual_edited"] is False
    with isolated_jobs_dir():
        job_id = "legacy-resegment"
        job = make_job(job_id, text="Historical edited text.")
        job.pop("raw_segments")
        job.pop("segments")
        job["paragraphs"][0].pop("raw_text")
        save_job(job)
        before = load_job(job_id)
        asyncio.run(main.resegment(job_id, main.ResegmentRequest(api_key="")))
        after = load_job(job_id)
        output["legacy_without_asr"] = {"raw_text_before": before["paragraphs"][0].get("raw_text"),
                                        "raw_text_after": after["paragraphs"][0].get("raw_text"),
                                        "raw_segments_after": after["raw_segments"]}
        assert not before["paragraphs"][0].get("raw_text") and after["paragraphs"][0]["raw_text"]
    return output


def segmentation_boundaries():
    # Every Whisper segment holds the end of one sentence and the start of the next.
    source = [{"start": i * 10.0, "end": i * 10.0 + 9, "speaker_id": "S1",
               "text": f"finished item {i}. then we"} for i in range(25)]
    pieces = split_segments_at_sentences(source)
    fallback = build_paragraphs(pieces, [0] * len(pieces), "en")
    def handle(request):
        return response(request, {"breaks": [10]})
    with mock_client(handle):
        plan = segmentation.semantic_paragraph_breaks(pieces, "synthetic-key", "http://audit.invalid/v1", "synthetic")
    semantic = build_paragraphs(pieces, [0] * len(pieces), "en", break_before=plan)
    output = {"fallback_paragraph_count": len(fallback),
            "fallback_sentences": [sentence_count(p["text"]) for p in fallback],
            "semantic_breaks": sorted(plan),
            "breaks_after_mid_sentence_fragments": [i for i in sorted(plan) if pieces[i - 1]["text"].endswith("then we")],
            "semantic_first_paragraph_tail": semantic[0]["text"][-80:],
            "source_sentence_ends": sum(p["text"].count(".") for p in source)}
    assert output["fallback_paragraph_count"] == 1 and output["fallback_sentences"][0] > 12
    assert output["breaks_after_mid_sentence_fragments"] and semantic[0]["text"].endswith("Then we.")
    return output


def main_probe():
    results = {"translation_delete": [translation_delete(s) for s in (200, 400, 503)],
               "segmentation_delete": [segmentation_delete(s) for s in (200, 400, 503)],
               "export_overlap": {ext: export_overlap(ext) for ext in ("md", "docx")},
               "resegment_provenance": resegment_provenance(),
               "segmentation_boundaries": segmentation_boundaries()}
    return results


if __name__ == "__main__":
    with contextlib.redirect_stdout(sys.stderr):
        results = main_probe()
    print(json.dumps(results, ensure_ascii=False, indent=2))
