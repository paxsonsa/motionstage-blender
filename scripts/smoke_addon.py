from __future__ import annotations

import argparse
import importlib
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _script_argv() -> list[str]:
    """Return arguments intended for this script.

    When run via `blender --python scripts/smoke_addon.py -- <args>`, Blender's
    own arguments precede the `--` separator; everything after it is ours.
    """
    argv = sys.argv
    if "--" in argv:
        return argv[argv.index("--") + 1 :]
    return argv[1:]


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Smoke test the motionstage_blender add-on import and register/unregister."
    )
    parser.add_argument(
        "--require-bpy",
        action="store_true",
        help="Fail (non-zero exit) unless a real bpy module is available and "
        "register()/unregister() complete without raising.",
    )
    parser.add_argument(
        "--addon-dir",
        type=Path,
        default=ROOT,
        help="Directory containing the motionstage_blender package to import "
        "(for example an extracted bundle). Defaults to the repository root.",
    )
    return parser.parse_args(argv)


def main() -> int:
    args = _parse_args(_script_argv())

    addon_dir = args.addon_dir.resolve()
    if not addon_dir.exists():
        print(f"Add-on directory not found: {addon_dir}", file=sys.stderr)
        return 1
    if str(addon_dir) not in sys.path:
        sys.path.insert(0, str(addon_dir))

    try:
        module = importlib.import_module("motionstage_blender")
    except Exception:
        traceback.print_exc()
        print(f"Failed to import motionstage_blender from {addon_dir}", file=sys.stderr)
        return 1

    for attribute in ("bl_info", "register", "unregister"):
        if not hasattr(module, attribute):
            print(f"motionstage_blender is missing '{attribute}'", file=sys.stderr)
            return 1

    has_bpy = getattr(module, "bpy", None) is not None
    if args.require_bpy and not has_bpy:
        print(
            "--require-bpy was set but bpy is not importable; "
            "run this script inside Blender (blender --background --python ...)",
            file=sys.stderr,
        )
        return 1

    if has_bpy:
        try:
            module.register()
            module.unregister()
        except Exception:
            traceback.print_exc()
            print("motionstage_blender register()/unregister() raised", file=sys.stderr)
            return 1
        print("motionstage_blender register/unregister smoke test passed (bpy available)")
    else:
        print(
            "motionstage_blender import smoke test passed "
            "(bpy unavailable; register/unregister not exercised)"
        )
    return 0


if __name__ == "__main__":
    exit_code = main()
    if exit_code != 0:
        # sys.exit() inside `blender --python` quits Blender with this code;
        # combined with --python-exit-code it guarantees a non-zero CI failure.
        sys.exit(exit_code)
