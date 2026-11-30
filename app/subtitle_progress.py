"""Short-lived, per-export progress for the desktop subtitle dialog."""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Callable, Iterator
from uuid import UUID

_TTL_SECONDS = 900
_MAX_ENTRIES = 256
_lock = threading.Lock()
_states: dict[tuple[str, UUID], tuple[float, str]] = {}


def _expire(now: float) -> None:
    for key, (updated, _) in list(_states.items()):
        if now - updated >= _TTL_SECONDS:
            del _states[key]


def _publish(job_id: str, export_id: UUID, stage: str) -> None:
    with _lock:
        now = time.monotonic()
        _expire(now)
        key = (job_id, export_id)
        if key not in _states and len(_states) >= _MAX_ENTRIES:
            del _states[min(_states, key=lambda item: _states[item][0])]
        _states[key] = (now, stage)


def get_stage(job_id: str, export_id: UUID) -> str:
    with _lock:
        _expire(time.monotonic())
        # The first poll can arrive before the export request starts.
        return _states.get((job_id, export_id), (0, "preparing"))[1]


@contextmanager
def track_progress(job_id: str, export_id: UUID | None) -> Iterator[Callable[[str], None] | None]:
    if export_id is None:
        yield None
        return

    def publish(stage: str) -> None:
        _publish(job_id, export_id, stage)

    publish("preparing")
    try:
        yield publish
    except BaseException:
        publish("failed")
        raise
    else:
        publish("rendering")
