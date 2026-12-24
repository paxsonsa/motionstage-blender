# SPDX-FileCopyrightText: 2026 Andrew Paxson
# SPDX-License-Identifier: GPL-3.0-or-later
"""Runs inside Blender: enable the add-on, then run whatever the test asks for."""
import json
import os
import pathlib
import sys
import time
import traceback

import bpy

BOX = pathlib.Path(os.environ["MS_BOX"])
PKG = "bl_ext.user_default.motionstage"


def serve():
    f = BOX / "cmd.py"
    if f.exists():
        code = f.read_text()
        f.unlink()
        env = {"bpy": bpy, "S": sys.modules[PKG + ".session"].STAGE, "sc": sys.modules[PKG + ".scene"], "result": None, "time": time}
        try:
            exec(code, env)
            out = {"ok": True, "result": env["result"]}
        except Exception:
            out = {"ok": False, "error": traceback.format_exc()}
        (BOX / "out.tmp").write_text(json.dumps(out))
        (BOX / "out.tmp").rename(BOX / "out.json")
    return 0.01


def go():
    import addon_utils
    addon_utils.enable(PKG, default_set=True)
    bpy.app.timers.register(serve, persistent=True)
    (BOX / "up").write_text("1")


bpy.context.preferences.view.show_splash = False
bpy.app.timers.register(go, first_interval=0.5)
