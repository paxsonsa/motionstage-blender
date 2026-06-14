"""Headless runtime smoke test for the MotionStage Blender add-on.

Validates, without the GUI, the parts a rebuild can break:
  1. the add-on imports and registers/unregisters cleanly (bpy wiring + timer),
  2. the vendored compiled SDK (`motionstage_sdk_rust`) imports, and
  3. the in-process server starts, accepts the off-thread video push path, and stops.

Run it inside Blender (it needs `bpy`):

    /Applications/Blender.app/Contents/MacOS/Blender \
        --background --python scripts/smoke_runtime.py

Exits non-zero on failure so it can gate the rebuild loop.
`scripts/dev-rebuild.sh` runs this automatically.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Make the live add-on repo and the vendored SDK importable, the same way the
# add-on does at runtime (vendor/site-packages is populated by dev-rebuild.sh).
for path in (ROOT, ROOT / "vendor" / "site-packages"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))


def main() -> int:
    # 1) add-on register/unregister
    addon = importlib.import_module("motionstage_blender")
    addon.register()
    addon.unregister()
    print("[smoke] add-on register/unregister OK")

    # 2) compiled SDK imports (this is what a Rust rebuild changes)
    try:
        import motionstage_sdk_rust as native
    except ImportError as err:
        print(f"[smoke] FAIL: compiled SDK not importable: {err}")
        print("[smoke]   run scripts/dev-rebuild.sh (without --addon-only) first")
        return 1

    # 3) in-process server start + off-thread video push (Phase 1) + stop
    server = native.MotionStageServer(name="smoke", discoverable=False)
    endpoint = server.start()
    print(f"[smoke] SDK server started at {endpoint}")
    server.set_master_video_descriptor(320, 240, 24)
    frame = bytes([128]) * (320 * 240 * 4)
    for _ in range(30):
        server.push_video_frame(frame, 0)  # must return immediately; encode/push are off-thread
    print(f"[smoke] off-thread video push OK (peers={server.video_peer_count()})")
    server.stop()

    print("[smoke] motionstage runtime smoke PASSED")
    return 0


if __name__ == "__main__":
    try:
        rc = main()
    except Exception:  # pragma: no cover - surfaced to the rebuild loop
        import traceback

        traceback.print_exc()
        rc = 1
    sys.exit(rc)
