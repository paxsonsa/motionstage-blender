# SPDX-FileCopyrightText: 2026 Andrew Paxson
# SPDX-License-Identifier: GPL-3.0-or-later
import inspect
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dist/motionstage"))  # the client that scripts/build.py unpacked
BLENDER = os.environ.get("BLENDER", "/Applications/Blender.app/Contents/MacOS/Blender")


class Blender:
    """A real, visible Blender with its own settings folder."""

    def __init__(self, box):
        self.box = box
        shutil.copytree(ROOT / "dist/motionstage_blender", box / "res/extensions/user_default/motionstage")
        env = dict(os.environ, BLENDER_USER_RESOURCES=str(box / "res"), MS_BOX=str(box), MOTIONSTAGE_DATA=str(box / "data"))
        self.log = open(box / "blender.log", "w")
        boot = str(pathlib.Path(__file__).with_name("boot.py"))
        self.proc = subprocess.Popen([BLENDER, "--factory-startup", "--no-window-focus", "--enable-event-simulate", "-p", "40", "40", "1200", "760",
                                      "--python", boot], env=env, stdout=self.log, stderr=subprocess.STDOUT)
        self.links = []
        self.asking = False
        self.wait(lambda: (box / "up").exists(), 40)

    def wait(self, check, timeout=5.0, every=None):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            for link in self.links:
                link.poll()
            if every:
                every()
            r = check()
            if r:
                return r
            time.sleep(0.003)
        raise AssertionError("timed out\n" + self.both_sides(check) + (self.box / "blender.log").read_text()[-3000:])

    def both_sides(self, check):
        """What the device and Blender each believe, for when a wait runs out."""
        if self.asking or not self.links:
            return ""
        self.asking = True
        try:
            stage = self.links[0].stage
            here = {s["name"]: (s["focus"], {k: c["value"] for k, c in s["channels"].items()}) for s in stage["subjects"].values()}
            there = self.run("result=[str(S.known), str(S.chosen), str(S.follow), str(S.told), str(S.seen), {k: S.focus_mode(k) for k in S.known}, "
                             "[(o.name, o.type, [round(v, 2) for v in o.matrix_world.translation]) for o in bpy.context.scene.objects]]", 5)
            return "%s\ndevice: %s\ntimeline: %s\nblender: %s\n" % (inspect.getsource(check), here, stage["timeline"], "\n  ".join(map(str, there)))
        except Exception as e:
            return "no answer from Blender: %r\n" % e
        finally:
            self.asking = False

    def run(self, code, timeout=20):
        out = self.box / "out.json"
        out.unlink(missing_ok=True)
        (self.box / "cmd.tmp").write_text(code)
        (self.box / "cmd.tmp").rename(self.box / "cmd.py")
        self.wait(out.exists, timeout)
        r = json.loads(out.read_text())
        assert r["ok"], r.get("error")
        return r["result"]

    def close(self):
        for link in self.links:
            link.close()
        self.proc.terminate()
        self.proc.wait(10)


@pytest.fixture(scope="session")
def b(tmp_path_factory):
    blender = Blender(pathlib.Path(os.environ.get("MS_KEEP") or tmp_path_factory.mktemp("blender")))
    yield blender
    blender.close()
