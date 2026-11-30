"""Synthetic API-to-Swift fixtures and a mocked local-file CLI run."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import runpy
import sys
from unittest.mock import patch

p = runpy.run_path(str(Path(__file__).with_name("update_probes.py")))
from app import cli, pipeline
from app.segmentation import SegmentationError


def fixtures(output):
    output.mkdir(exist_ok=True, parents=True)
    results = {}
    with p["isolated_jobs_dir"]():
        for job_id in ["healthy", "bad-paragraph-id", "bad-resegment-warning"]:
            job = p["make_job"](job_id)
            if job_id == "bad-paragraph-id":
                job["paragraphs"][0]["id"] = 123
            elif job_id == "bad-resegment-warning":
                job["resegment_warning"] = {"unexpected": True}
            p["save_job"](job)
        with p["TestClient"](p["main"].app, base_url="http://127.0.0.1:8765") as client:
            headers = {"X-Transcriptor-Token": p["main"].security.TOKEN}
            listing = client.get("/api/jobs", headers=headers)
            assert listing.status_code == 200
            (output / "list.json").write_text(listing.text)
            summaries = {j["id"]: j for j in listing.json()}
            for job_id in summaries:
                detail = client.get(f"/api/jobs/{job_id}", headers=headers)
                (output / f"{job_id}.json").write_text(detail.text)
                results[job_id] = {"detail_status": detail.status_code, "corrupt": summaries[job_id]["corrupt"]}
                assert detail.status_code == 200 and not summaries[job_id]["corrupt"]
    return results


def cli_json():
    with p["isolated_jobs_dir"]() as (root, jobs):
        audio = root / "synthetic.wav"
        audio.write_bytes(b"synthetic mocked audio only")
        stdout, stderr = io.StringIO(), io.StringIO()
        segments = [{"start": i, "end": i + 1, "text": f"Synthetic sentence {i}."} for i in range(15)]
        with (patch.object(pipeline, "probe_duration", return_value=15),
              patch.object(pipeline, "extract_audio"),
              patch.object(pipeline, "transcribe", return_value=segments),
              patch.object(pipeline, "diarize_segments", return_value=([0] * 15, 1)),
              patch.object(pipeline, "semantic_paragraph_breaks", side_effect=SegmentationError("synthetic offline failure")),
              patch.object(pipeline, "correct_paragraphs", return_value={"applied": 0, "rejected": 0, "batches": 1, "errors": []}),
              contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
            code = cli.main(["--file", str(audio), "--num-speakers", "1", "--json", "--ai-correction",
                             "--deepseek-api-key", "synthetic-key", "--deepseek-base-url", "http://audit.invalid/v1"])
        content = stdout.getvalue()
        try:
            json.loads(content)
            valid = True
        except json.JSONDecodeError:
            valid = False
        summary = json.loads(content.splitlines()[-1])
        result = {"exit_code": code, "stdout_is_valid_json": valid, "stdout_first_line": content.splitlines()[0],
                  "final_summary_status": summary["status"], "stderr": stderr.getvalue(),
                  "exports_created": sorted(summary["exports"])}
        assert code == 0 and summary["status"] == "done" and not valid
        return result


if __name__ == "__main__":
    results = {"api_decode_fixtures": fixtures(Path(sys.argv[1])), "cli_json": cli_json()}
    print(json.dumps(results, ensure_ascii=False, indent=2))
