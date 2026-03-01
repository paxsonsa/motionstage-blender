from __future__ import annotations

import json
from pathlib import Path

from .models import MotionStageRun


def save_run(path: str | Path, run: MotionStageRun) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(run.to_dict(), indent=2), encoding="utf-8")


def load_run(path: str | Path) -> MotionStageRun:
    source = Path(path)
    payload = json.loads(source.read_text(encoding="utf-8"))
    return MotionStageRun.from_dict(payload)
