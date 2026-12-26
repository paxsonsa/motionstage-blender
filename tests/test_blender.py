# SPDX-FileCopyrightText: 2026 Andrew Paxson
# SPDX-License-Identifier: GPL-3.0-or-later
"""The whole path: phone, hub, Blender and back. Tests run in order on one Blender."""
import math
import os
import pathlib
import subprocess
import time

import pytest

from desk import Desk
from motionstage import Device
from motionstage.check import FIX, check

CAM = "bpy.data.objects['Camera']"


def sid(b):
    return b.run("result = S.objects.by_uid[%s.session_uid]" % CAM)


@pytest.fixture(scope="session")
def phone(b):
    url = b.run("S.start(); result = S.pairing['url']")
    d = Device(url, "Test phone")
    d.frames = []
    d.on_video = d.frames.append
    b.links.append(d)
    return d


def test_the_scene_is_on_stage(b, phone):
    cams = [s for s in phone.stage["subjects"].values() if s["kind"] == "camera"]
    assert [c["name"] for c in cams] == ["Camera"]
    assert cams[0]["channels"]["focal"]["value"] == 50 and cams[0]["aspect"] == pytest.approx(16 / 9, abs=1e-3)
    assert phone.stage["host"]["app"].startswith("Blender")


def test_walking_moves_the_camera_the_right_way(b, phone):
    cam = sid(b)
    # Level camera at the origin looking along Blender's +Y.
    b.run("from mathutils import Matrix\n%s.matrix_world = Matrix.Rotation(1.5707963, 4, 'X')" % CAM)
    time.sleep(0.3)
    phone.request("rig.grab", {"subject": cam})
    phone.request("rig.config", {"steady": 0})
    phone.pose((0, 1.5, 0))
    phone.request("rig.engage", {"on": True})
    t0 = time.monotonic()
    b.wait(lambda: time.monotonic() - t0 > 0.6, every=lambda: (phone.pose((0.5, 1.75, -2.0)), time.sleep(0.01)))
    loc, fwd = b.run("from mathutils import Vector\nm=%s.matrix_world\nresult=[list(m.translation), list(m.to_3x3()@Vector((0,0,-1)))]" % CAM)
    # Right is +X, forward is +Y, up is +Z.
    assert loc == pytest.approx([0.5, 2.0, 0.25], abs=1e-3)
    assert fwd == pytest.approx([0, 1, 0], abs=1e-3)


def test_dials_go_both_ways(b, phone):
    cam = sid(b)
    phone.request("channel.set", {"subject": cam, "channel": "focal", "value": 85})
    phone.request("channel.set", {"subject": cam, "channel": "focus", "value": 4.2})
    b.wait(lambda: b.run("result=round(%s.data.lens,3)" % CAM) == 85)
    assert b.run("result=round(%s.data.dof.focus_distance,3)" % CAM) == pytest.approx(4.2)
    b.run("%s.data.lens = 24" % CAM)
    b.wait(lambda: phone.stage["subjects"][cam]["channels"]["focal"]["value"] == 24)


LOOK = "[a.spaces[0].shading for a in bpy.context.window_manager.windows[0].screen.areas if a.type=='VIEW_3D'][0].type='%s'"
SAMPLES = "result = bpy.context.scene.eevee.taa_samples"


@pytest.mark.parametrize("look", ["SOLID", "MATERIAL"])
def test_live_view_rate_latency_and_picture(b, phone, look):
    b.run(LOOK % look)
    cam = sid(b)
    phone.request("rig.engage", {"on": False})
    # Aim at the default cube.
    b.run("""from mathutils import Matrix, Vector
c=%s
c.data.lens = 35
c.matrix_world = Matrix.Translation((7.36,-6.93,4.96)) @ Vector((-7.36,6.93,-4.96)).to_track_quat('-Z','Y').to_matrix().to_4x4()""" % CAM)
    time.sleep(0.4)
    phone.request("rig.engage", {"on": True})
    lags = []

    def got(v):
        phone.frames.append(v)
        if v.t:
            lags.append((time.perf_counter_ns() // 1000 - v.t) / 1000)

    phone.on_video = got
    phone.frames.clear()
    phone.request("view.open", {"subject": cam, "height": 720, "fps": 30})
    t0 = time.monotonic()
    pitch = -0.46

    def walk():
        t = time.monotonic() - t0
        phone.pose((0.3 * math.sin(t * 2), 1.5, 0), (math.sin(pitch / 2), 0, 0, math.cos(pitch / 2)))
        time.sleep(1 / 90)

    b.wait(lambda: time.monotonic() - t0 > 1, every=walk)
    warm = len(phone.frames)
    lags.clear()
    b.wait(lambda: time.monotonic() - t0 > 4, timeout=9, every=walk)
    frames = list(phone.frames)
    lags.sort()
    out = pathlib.Path(os.environ.get("MS_SHOTS", b.box))
    data = bytearray()
    for f in frames:
        i = 0
        while i < len(f.data):
            n = int.from_bytes(f.data[i:i + 4], "big")
            data += b"\0\0\0\1" + f.data[i + 4:i + 4 + n]
            i += 4 + n
    (b.box / "view.h264").write_bytes(data)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", b.box / "view.h264", "-vf", "select=eq(n\\,40)",
                    "-frames:v", "1", out / "view.png"], check=True)
    fps, mid = (len(frames) - warm) / 3, lags[len(lags) // 2]
    b.run(LOOK % "SOLID")
    line = look.lower() + " live view %dx%d: %.1f fps, pose to frame received: median %.1f ms, p95 %.1f ms, %.1f Mbit/s" % (
        frames[-1].width, frames[-1].height, fps, mid, lags[int(len(lags) * .95)], sum(len(f.data) for f in frames) * 8 / 4e6)
    print("\n" + line)
    assert frames[-1].height == 720 and fps > 24 and mid < 50


def test_tap_to_focus_hits_the_cube(b, phone):
    cam = sid(b)
    got = phone.request("host.pick", {"subject": cam, "u": 0.5, "v": 0.5})
    assert got["hit"] and got["name"] == "Cube" and 9 < got["depth"] < 13
    assert phone.request("host.pick", {"subject": cam, "u": 0.01, "v": 0.01}) == {"hit": False}
    assert phone.request("host.track", {"subject": cam, "u": 0.5, "v": 0.5})["name"] == "Cube"
    # Focus stays on that spot while the object moves, and lets go when someone sets a distance.
    focus = lambda: phone.stage["subjects"][cam]["channels"]["focus"]["value"]
    b.wait(lambda: abs(focus() - got["depth"]) < 0.02)
    b.run("bpy.data.objects['Cube'].location += %s.matrix_world.to_3x3().col[2] * 2" % CAM)
    b.wait(lambda: abs(focus() - (got["depth"] - 2)) < 0.02)
    b.run("bpy.data.objects['Cube'].location = (0, 0, 0)")
    b.wait(lambda: abs(focus() - got["depth"]) < 0.02)
    phone.request("channel.set", {"subject": cam, "channel": "focus", "value": 5})
    b.run("bpy.data.objects['Cube'].location.x += 0.5")
    time.sleep(0.3)
    b.wait(lambda: abs(focus() - 5) < 1e-3 and abs(b.run("result=%s.data.dof.focus_distance" % CAM) - 5) < 1e-3)
    b.run("bpy.data.objects['Cube'].location.x = 0")


def test_a_take_becomes_keyframes_that_match_what_was_seen(b, phone):
    cam = sid(b)
    b.run("bpy.context.scene.frame_set(10)")
    b.wait(lambda: phone.stage["timeline"]["frame"] == 10)
    phone.request("take.record")
    t0 = time.monotonic()

    def walk():
        phone.pose((time.monotonic() - t0, 1.5, 0))
        time.sleep(1 / 90)

    b.wait(lambda: time.monotonic() - t0 > 1.0, every=walk)
    # The scene plays along while recording.
    assert b.run("result=bpy.context.scene.frame_current") > 25
    b.wait(lambda: time.monotonic() - t0 > 1.5, every=walk)
    take = phone.request("take.cut")
    phone.request("rig.engage", {"on": False})
    data = phone.request("take.get", {"take": take["id"]})
    n = data["frames"]
    assert data["start"] == 10 and 30 <= n <= 42
    b.wait(lambda: b.run("result=S.notice").startswith("1A_T01 is on"))
    a = b.run("d=%s.animation_data\nresult=[d.action.name, list(d.action.frame_range), d.action_slot is not None]" % CAM)
    assert a == ["1A_T01 Camera", [10.0, 10.0 + n - 1], True]
    phone.request("rig.release")
    i = n // 2
    x, y, z = data["subjects"][cam]["pose"][i][:3]
    loc = b.run("s=bpy.context.scene\ns.frame_set(%d)\nresult=list(%s.evaluated_get(bpy.context.evaluated_depsgraph_get()).matrix_world.translation)" % (10 + i, CAM))
    assert loc == pytest.approx([x, -z, y], abs=1e-3)
    assert b.run("result=%s.data.animation_data.action.name" % CAM) == "1A_T01 Camera lens"


def test_review_overrides_and_undo_does_not_break_the_stage(b, phone):
    take = next(iter(phone.stage["takes"]))
    phone.request("take.play", {"take": take})
    b.wait(lambda: phone.stage["timeline"]["state"] == "playing" and phone.frame_now() > 14)
    phone.request("timeline.pause")
    before = sid(b)
    b.run("w=bpy.context.window_manager.windows[0]\nwith bpy.context.temp_override(window=w):\n    bpy.ops.ed.undo()")
    time.sleep(0.6)
    assert sid(b) == before
    phone.request("host.pick", {"subject": before, "u": 0.5, "v": 0.5})


def test_new_camera_props_and_lights(b, phone):
    made = phone.request("host.camera", {"from": sid(b)})["subject"]
    b.wait(lambda: made in phone.stage["subjects"])
    b.run("c=bpy.data.objects['Cube']; c['wobble']=0.5; c.motionstage_exposed=True; bpy.data.objects['Light'].motionstage_exposed=True")
    cube = b.wait(lambda: next((k for k, s in phone.stage["subjects"].items() if s["name"] == "Cube"), None))
    b.wait(lambda: any(s["kind"] == "light" and "energy" in s["channels"] for s in phone.stage["subjects"].values()))
    phone.request("channel.set", {"subject": cube, "channel": "prop:wobble", "value": 0.9})
    b.wait(lambda: abs(b.run("result=bpy.data.objects['Cube']['wobble']") - 0.9) < 1e-5)
    # Duplicating an object must not produce two subjects with one id.
    b.run("bpy.context.scene.collection.objects.link(bpy.data.objects['Cube'].copy())")
    b.wait(lambda: len([1 for s in phone.stage["subjects"].values() if s["name"].startswith("Cube")]) == 2)


def test_focus_off_and_the_checkbox_are_one_thing(b, phone):
    cam = sid(b)
    dof = lambda: b.run("result=%s.data.dof.use_dof" % CAM)
    mode = lambda: phone.stage["subjects"][cam]["focus"]["mode"]
    phone.request("focus.set", {"subject": cam, "mode": "off"})
    b.wait(lambda: not dof())
    phone.request("channel.set", {"subject": cam, "channel": "focus", "value": 6})
    b.wait(dof)
    b.run("%s.data.dof.use_dof = False" % CAM)
    b.wait(lambda: mode() == "off")
    b.run("%s.data.dof.use_dof = True" % CAM)
    b.wait(lambda: mode() == "manual")


def test_auto_focus_stays_with_the_person_nearest_the_middle(b, phone):
    cam = sid(b)
    phone.request("take.close")  # a playing take has its own focus
    b.wait(lambda: b.run("result = S.host.stage['timeline']['take']") is None)
    time.sleep(0.3)  # its last pose may still be on the way, and would move the camera back
    b.run("""from mathutils import Matrix
c=%s
c.animation_data_clear(); c.data.animation_data_clear()
c.matrix_world = Matrix.Translation((0,-30,1.6)) @ Matrix.Rotation(1.5707963, 4, 'X')
c.data.lens = 35
for n, x, y in (('Ana', 0.3, -25), ('Ben', 2.2, -22)):
    a = bpy.data.objects.new(n, bpy.data.armatures.new(n))
    bpy.context.scene.collection.objects.link(a)
    a.location = (x, y, 0)
    bpy.context.view_layer.objects.active = a
    bpy.ops.object.mode_set(mode='EDIT')
    e = a.data.edit_bones.new('Head'); e.head, e.tail = (0, 0, 1.5), (0, 0, 1.8)
    bpy.ops.object.mode_set(mode='OBJECT')""" % CAM)
    focus = lambda: phone.stage["subjects"][cam]["focus"]
    dist = lambda: phone.stage["subjects"][cam]["channels"]["focus"]["value"]
    phone.request("channel.set", {"subject": cam, "channel": "focus", "value": 12})
    phone.request("focus.set", {"subject": cam, "mode": "auto"})
    seen = []
    b.wait(lambda: abs(dist() - 5) < 0.05, every=lambda: seen.append(dist()))
    assert len(set(seen)) > 8, "it eases over, it does not jump"
    b.wait(lambda: focus()["target"] == "Ana")
    u, v = focus()["at"]
    assert 0.5 < u < 0.62 and v == pytest.approx(0.5, abs=0.05)
    # A new distance and auto focus in one breath: the hub and Blender must not end up apart.
    phone.request("focus.set", {"subject": cam, "mode": "manual"})
    phone.request("channel.set", {"subject": cam, "channel": "focus", "value": 5})
    b.wait(lambda: abs(b.run("result=%s.data.dof.focus_distance" % CAM) - 5) < 1e-3)
    phone.notify("channel.set", {"subject": cam, "channel": "focus", "value": 12})
    phone.notify("focus.set", {"subject": cam, "mode": "auto"})
    b.wait(lambda: focus()["mode"] == "auto" and abs(dist() - 5) < 0.05)
    # Ana walks out of the middle and Ben takes over. Then somebody pulls by hand.
    b.run("bpy.data.objects['Ana'].location.x = 1.9; bpy.data.objects['Ben'].location.x = 0")
    b.wait(lambda: focus()["target"] == "Ben" and abs(dist() - 8) < 0.1)
    phone.request("channel.set", {"subject": cam, "channel": "focus", "value": 3})
    time.sleep(0.4)
    b.wait(lambda: dist() == 3 and focus() == {"mode": "manual", "target": "", "at": None})
    b.run("[bpy.data.objects.remove(bpy.data.objects[n]) for n in ('Ana', 'Ben')]")


def test_any_number_goes_on_a_wheel_and_into_the_take(b, phone):
    cam = sid(b)
    b.run("""o=bpy.data.objects['Cube']
bpy.context.view_layer.objects.active = o
bpy.ops.motionstage.control_add(path='rotation_euler[0]')
bpy.ops.motionstage.control_add(path='location[2]')
o.keyframe_insert('location', index=0, frame=1)
l=bpy.data.objects['Light']
bpy.context.view_layer.objects.active = l
bpy.ops.motionstage.control_add(path='data.shadow_soft_size')""")
    cube = b.wait(lambda: next((k for k, s in phone.stage["subjects"].items() if s["name"] == "Cube" and "path:location[2]" in s["channels"]), None))
    pitch = phone.stage["subjects"][cube]["channels"]["path:rotation_euler[0]"]
    assert (pitch["label"], pitch["unit"], pitch["min"], pitch["max"]) == ("Rotation X", "°", -180, 180)
    b.wait(lambda: any("path:data.shadow_soft_size" in s["channels"] for s in phone.stage["subjects"].values()))
    phone.request("rig.grab", {"subject": cam})
    phone.request("timeline.seek", {"frame": 1})
    phone.request("take.record")
    time.sleep(0.2)
    phone.request("channel.go", {"subject": cube, "channel": "path:rotation_euler[0]", "value": 90, "time": 0.4})
    t0 = time.monotonic()
    b.wait(lambda: time.monotonic() - t0 > 0.7)
    take = phone.request("take.cut")
    b.wait(lambda: "Cube" in b.run("result=S.notice"))
    curves = b.run("""a=bpy.data.objects['Cube'].animation_data
bag=a.action.layers[0].strips[0].channelbag(a.action_slot)
result=[[f.data_path, f.array_index, len(f.keyframe_points), f.evaluate(1), f.evaluate(%d)] for f in bag.fcurves]""" % take["take"]["frames"])
    keyed = {(c[0], c[1]): c[2:] for c in curves}
    assert keyed[("location", 0)][0] == 1, "other animation on it stays"
    n, first, last = keyed[("rotation_euler", 0)]
    assert n == take["take"]["frames"] and first == pytest.approx(0, abs=1e-3) and last == pytest.approx(math.pi / 2, abs=0.02)
    assert ("location", 2) not in keyed, "only what changed is keyed"


def test_the_last_take_does_not_pull_focus_during_the_next(b, phone):
    cam = sid(b)
    phone.request("channel.set", {"subject": cam, "channel": "focal", "value": 28})
    phone.request("take.record")
    time.sleep(0.3)
    phone.request("take.cut")
    b.wait(lambda: b.run("result=bool(%s.data.animation_data and %s.data.animation_data.action)" % (CAM, CAM)))
    phone.request("take.record")
    phone.request("channel.set", {"subject": cam, "channel": "focal", "value": 75})
    t0 = time.monotonic()
    b.wait(lambda: time.monotonic() - t0 > 1.0)
    assert phone.stage["subjects"][cam]["channels"]["focal"]["value"] == 75
    take = phone.request("take.get", {"take": phone.request("take.cut")["id"]})
    assert take["subjects"][cam]["channels"]["focal"][-1] == 75


def test_a_device_sets_the_frame_rate(b, phone):
    phone.request("timeline.set", {"fps": 23.976})
    b.wait(lambda: b.run("r=bpy.context.scene.render; result=[r.fps, round(r.fps_base,4)]") == [24, 1.001])
    time.sleep(0.5)
    phone.poll()
    assert phone.stage["timeline"]["fps"] == pytest.approx(23.976, abs=1e-3)
    phone.request("timeline.set", {"fps": 24})
    b.wait(lambda: b.run("r=bpy.context.scene.render; result=[r.fps, r.fps_base]") == [24, 1.0])


def test_a_busy_camera_does_not_starve_the_others(b, phone):
    cam, made = [k for k, s in phone.stage["subjects"].items() if s["kind"] == "camera"][:2]
    seen = {}
    phone.on_video = lambda v: seen.__setitem__(v.handle, seen.get(v.handle, 0) + 1)
    b.run(LOOK % "MATERIAL")
    phone.request("view.open", {"subject": cam, "height": 1080, "fps": 60})
    phone.request("view.open", {"subject": made, "height": 240, "fps": 8})
    t0 = time.monotonic()
    b.wait(lambda: time.monotonic() - t0 > 3, every=lambda: b.run("bpy.data.objects['Cube'].location.x += 0.001; S.dirty()"))
    busy, small = (seen.get(phone.stage["subjects"][k]["handle"], 0) for k in (cam, made))
    b.run(LOOK % "SOLID")
    phone.request("view.close", {"subject": made})
    assert small >= 12 and busy > small, (busy, small)


def test_a_machine_follows_what_blender_animates(b, phone):
    """A motion base wants every frame of the car, not ten a second, and nobody has to watch it."""
    b.run("""import math
o = bpy.data.objects.new("Buck", None)
bpy.context.scene.collection.objects.link(o)
o.motionstage_exposed = True
for f in range(1, 73):
    o.location.z = f / 24
    o.rotation_euler.x = -math.radians(f / 4)
    o.keyframe_insert("location", frame=f)
    o.keyframe_insert("rotation_euler", frame=f)""")
    car = b.wait(lambda: next((k for k, s in phone.stage["subjects"].items() if s["name"] == "Buck"), None))
    for cam in list(phone.stage["views"]):
        phone.request("view.close", {"subject": cam})
    before = phone.stage["timeline"]["frame"]
    phone.request("timeline.seek", {"frame": 1})
    handle = phone.request("motion.open", {"subject": car})["handle"]
    time.sleep(0.2)
    phone.take_poses()
    got = []
    phone.request("timeline.play")
    b.wait(lambda: got and got[-1].position[1] > 2, every=lambda: got.extend(p for p in phone.take_poses() if p.handle == handle))
    phone.request("timeline.pause")
    phone.request("motion.close", {"subject": car})
    heights = [round(p.position[1] * 24) for p in got]
    print("followed %d of %d frames" % (len(set(heights)), heights[-1] - heights[0] + 1))
    assert len(set(heights)) >= 0.9 * (heights[-1] - heights[0] + 1)
    # The time it says it moved is the time the timeline had that frame.
    late = [(p.t - got[0].t) / 1e6 - (h - heights[0]) / 24 for p, h in zip(got, heights)]
    assert max(map(abs, late)) < 0.045, late
    b.run("bpy.data.objects.remove(bpy.data.objects['Buck'])")
    b.wait(lambda: car not in phone.stage["subjects"])
    phone.request("timeline.seek", {"frame": before})
    b.wait(lambda: b.run("result=bpy.context.scene.frame_current") == before)


def test_the_hub_page_opens_and_shows_what_blender_keyed(b, phone):
    b.run("""import webbrowser
webbrowser.open = lambda url: opened.append(url)
import builtins
builtins.opened = opened = []
bpy.ops.motionstage.page()""")
    page = b.run("result=opened[0]")
    assert page == b.run("result=S.hub.info['page']")
    d = Desk(page)
    b.links.append(d)
    d.poll()
    take = next(iter(d.stage["takes"]))
    assert d.stage["takes"][take]["sent"], "auto key counts too"
    assert "restart" in d.stage["host"]["can"]
    # The picture of every take was saved as a movie, watched or not.
    b.wait(lambda: d.stage["takes"][take]["films"])
    status, _, movie = d.get("/film/%s/0" % take, Range="bytes=0-63")
    assert status == 206 and movie[4:8] == b"ftyp"


def test_saving_moves_takes_next_to_the_file_and_reload_keeps_working(b, phone):
    f = b.box / "shot" / "scene.blend"
    f.parent.mkdir(exist_ok=True)
    before, count = sid(b), len(phone.stage["takes"])
    # Fewer samples while somebody watches, and the user's own number in the file.
    phone.request("view.open", {"subject": before, "height": 240, "fps": 10})
    b.wait(lambda: b.run(SAMPLES) == 4)
    b.run("bpy.ops.wm.save_as_mainfile(filepath=%r)" % str(f))
    assert len(list((f.parent / "motionstage_takes").glob("*.mstake"))) == len(phone.stage["takes"])
    movies = sum(len(t["films"]) for t in phone.stage["takes"].values())
    assert movies and len(list((f.parent / "motionstage_takes").glob("*.mp4"))) == movies
    b.wait(lambda: phone.stage["name"] == "scene" and len(phone.stage["takes"]) == count)
    b.wait(lambda: b.run(SAMPLES) == 4)
    for v in [k for k, s in phone.stage["subjects"].items() if s["kind"] == "camera"]:
        phone.request("view.close", {"subject": v})
    b.wait(lambda: b.run(SAMPLES) == 16)
    b.run("bpy.ops.wm.open_mainfile(filepath=%r)" % str(f))
    assert b.run(SAMPLES) == 16
    b.wait(lambda: before in phone.stage["subjects"] and len(phone.stage["takes"]) == count)
    assert sid(b) == before


def test_the_hub_page_can_restart_the_hub(b, phone):
    old = b.run("result=S.hub.process.pid")
    page, takes = b.run("result=S.hub.info['page']"), set(phone.stage["takes"])
    b.links[-1].request("hub.restart")
    b.wait(lambda: b.links[-1].closed)
    assert b.links[-1].bye == {"t": "bye", "again": True}
    b.links.clear()
    b.wait(lambda: b.run("result=S.on and S.hub.process.pid") not in (False, old), 10)
    assert b.run("result=[S.hub.info['page'], S.error]") == [page, ""], "an open page finds the new hub"
    d = Desk(page)
    b.links.append(d)
    assert set(d.stage["takes"]) == takes


def test_the_checker_has_nothing_to_fix(b, phone):
    """The same check we give to people who write their own integration."""
    b.links.clear()
    # Blender's own camera, which looks down at the cube.
    b.run("[bpy.data.objects.remove(o) for o in list(bpy.data.objects) if o.type == 'CAMERA' and o != %s]" % CAM)
    b.run("%s.matrix_world = __import__('mathutils').Matrix.LocRotScale((7.36, -6.93, 4.96), __import__('mathutils').Euler((1.109, 0, 0.815)), None)" % CAM)
    b.run("%s.animation_data_clear()" % CAM)
    b.wait(lambda: b.run("result = [s['kind'] for s in S.host.stage['subjects'].values()].count('camera')") == 1)
    keys = "result = len(bpy.data.actions)"
    had = b.run(keys)
    found = check(b.run("result = S.host.request('hub.pairing')['url']"))
    print(*("%-5s %-12s %s" % f for f in found), sep="\n")
    assert len(found) > 10 and not [f for f in found if f.level == FIX]
    assert b.run(keys) > had


def test_the_link_can_be_copied(b, phone):
    """A Raspberry Pi has no camera to scan the code with."""
    got = b.run("""import sys, types
ui = next(m for n, m in sys.modules.items() if n.endswith('.motionstage.ui'))
c = types.SimpleNamespace(window_manager=types.SimpleNamespace(clipboard=''))  # not the real one, that is yours
ui.MOTIONSTAGE_OT_copy_link.go(None, c)
result = c.window_manager.clipboard""")
    assert got.startswith("motionstage://") and "fp=" in got and "code=" in got


def test_no_errors_were_logged(b, phone):
    b.run("S.stop()")
    log = (b.box / "blender.log").read_text()
    assert "Traceback" not in log, log[-3000:]
