"""Recover word timing for completed legacy jobs, without changing job.json."""
from __future__ import annotations

import argparse
import time

from .subtitle_alignment import resolve_timing
from .utils import load_job


def backfill(job_id: str) -> None:
    job = load_job(job_id)
    if not job or job["status"] != "done":
        raise ValueError("需要已完成的转写任务")
    _, report = resolve_timing(job, deadline=time.monotonic() + 210)
    print(f"{job_id} 已对齐 {report['aligned_segments']}/{report['total_segments']} 个片段", flush=True)
    if not report["complete"]:
        raise RuntimeError(report["message"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("jobs", nargs="+")
    for job_id in parser.parse_args().jobs:
        backfill(job_id)
